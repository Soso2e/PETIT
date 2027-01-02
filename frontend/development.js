(() => {
  "use strict";
  const states = {
    proposed: "開始前の確認", queued: "順番待ち", running: "CLIが作業中",
    merging: "CI確認・マージ中",
    waiting_approval: "PC操作の承認待ち", ready_for_review: "レビュー待ち",
    merged_for_review: "マージ済み・レビュー待ち",
    checks_failed: "チェック失敗", cancelled: "取消済み", failed: "失敗",
    interrupted: "Core停止で中断", completed: "レビュー完了",
  };
  const operations = { write: "書き込み", move: "移動", delete: "削除", command: "コマンド実行" };
  const active = new Set(["queued", "running", "merging"]);
  const noticed = new Set(["ready_for_review", "merged_for_review", "failed", "checks_failed", "interrupted"]);
  const $ = (id) => document.getElementById(id);
  const phases = {
    workspace_ready: "作業場所を準備しました",
    workspace_continued: "前回の作業場所を引き継ぎました",
    session_resumed: "CLIの前回セッションを再開します",
    session_restarted: "前回セッションを再開できず、新しいセッションで続けます",
    model_request: "CLIに応答を依頼中…",
    cli_initialized: "CLIが応答を考えています…",
    cli_responding: "CLIから応答を受信中…",
    cli_validating: "CLIの応答を確認中…",
    model_response: "CLIの応答を受け取りました",
    read_file: "ファイルを読み取りました",
    write_file: "作業場所に書き込みました",
    list_pc_dir: "PCフォルダを確認しました",
    search_pc_files: "PCファイルを検索しました",
    read_pc_file: "PCファイルを読み取りました",
    copy_pc_file_to_workspace: "作業場所へコピーしました",
    tool_result: "ツール実行が完了しました",
    resumed_after_approval: "承認された操作を実行して再開しました",
    cli_tool: "CLIがツールを実行中…",
    repository_check: "テスト・検査結果を受け取りました",
    merging: "CI確認・マージを開始しました",
    ci_checking: "PRのCIを確認中…",
    pr_merging: "PRをマージ中…",
    pr_merged: "PRをマージしました",
    pr_merge_failed: "CI確認またはマージに失敗しました",
  };
  const retryPhases = {
    model_retry_timeout: "CLIが時間内に終了せず、応答を再試行中…",
    model_retry_temporarily_unavailable: "CLIの接続エラーから復旧中…",
    model_retry_invalid_cli_response: "CLIの応答形式を修正して再試行中…",
    model_retry_invalid_cli_protocol: "CLIの応答を再取得中…",
    model_retry_cli_incomplete: "CLIの応答が途中で終了したため、再試行中…",
    model_retry_cli_start_transient: "CLIの起動を再試行中…",
  };

  const progressStreams = new Map();
  const proposalPolls = new Map();
  let foregroundReads = new AbortController();
  const isCancelled = (error) => error.name === "AbortError";

  function closeStreamsIn(root) {
    for (const element of progressStreams.keys()) {
      if (root.contains(element)) closeProgress(element);
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      foregroundReads.abort();
      closeStreamsIn(document);
      for (const poll of proposalPolls.values()) poll.stop();
    } else {
      foregroundReads = new AbortController();
      for (const [box, poll] of proposalPolls) {
        if (box.isConnected) void poll.refresh();
      }
    }
  });
  let disconnectObserver = null;
  let disconnectObserving = false;

  function stopDisconnectObserverIfIdle() {
    if (disconnectObserving && progressStreams.size === 0 && proposalPolls.size === 0) {
      disconnectObserver?.disconnect();
      disconnectObserving = false;
    }
  }

  function ensureDisconnectObserver() {
    if (disconnectObserving || typeof MutationObserver !== "function") return;
    if (!disconnectObserver) {
      disconnectObserver = new MutationObserver(() => {
        for (const element of progressStreams.keys()) {
          if (!element.isConnected) closeProgress(element);
        }
        for (const [box, poll] of proposalPolls) {
          if (!box.isConnected) {
            poll.stop();
            proposalPolls.delete(box);
          }
        }
        stopDisconnectObserverIfIdle();
      });
    }
    disconnectObserver.observe(document.documentElement, { childList: true, subtree: true });
    disconnectObserving = true;
  }

  function closeProgress(element) {
    const progress = progressStreams.get(element);
    progress?.stream.close();
    progress?.finish?.();
    progressStreams.delete(element);
    delete element.dataset.progressStream;
    stopDisconnectObserverIfIdle();
  }

  function formatEventLine(event) {
    const label = retryPhases[event.kind] || phases[event.kind] || states[event.kind] || event.kind;
    return [event.created_at, label, event.detail].filter(Boolean).join(" · ");
  }

  // Live steps of the CLI: collapsible thinking text and one row per tool call or interim reply.
  function createTrace(host) {
    host.classList.add("development-trace");
    host.hidden = true;
    const thoughtBox = document.createElement("details");
    thoughtBox.className = "development-trace-thought";
    thoughtBox.hidden = true;
    const thoughtLabel = document.createElement("summary");
    const thoughtText = document.createElement("pre");
    thoughtBox.append(thoughtLabel, thoughtText);
    const list = document.createElement("ol");
    list.className = "development-trace-steps";
    host.append(thoughtBox, list);
    let key = "";
    return {
      update(thought, activity, live = true) {
        if (typeof thought === "string") {
          const text = thought.trim();
          thoughtBox.hidden = !text;
          const last = text.split("\n").filter(Boolean).at(-1) || "";
          thoughtLabel.textContent = (live ? "思考中 · " : "思考 · ") + last.slice(0, 90);
          if (thoughtText.textContent !== text) {
            thoughtText.textContent = text;
            thoughtText.scrollTop = thoughtText.scrollHeight;
          }
        }
        if (Array.isArray(activity)) {
          const next = activity.join("\n");
          if (next !== key) {
            key = next;
            const pinned = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
            list.replaceChildren(...activity.map((line) => {
              const row = document.createElement("li");
              const cut = line.indexOf(": ");
              if (cut > 0 && cut < 24) {
                append(row, "span", line.slice(0, cut)).className = "development-trace-kind";
                append(row, "code", line.slice(cut + 2));
              } else {
                append(row, "span", line);
              }
              return row;
            }));
            if (pinned) list.scrollTop = list.scrollHeight;
          }
        }
        list.dataset.live = String(Boolean(live));
        host.hidden = thoughtBox.hidden && !list.children.length;
      },
    };
  }

  function watchProgress(element, job, refresh, options = {}) {
    element.setAttribute("aria-live", "polite");
    const replyBox = options.replyBox || element.closest(".development-thread-reply");
    const trace = options.trace || null;
    const useStreaming = Boolean(options.streamReply && replyBox && window.PetitChatMotion?.createStreamingController);
    const labelFor = ({ status, phase, tool }) => {
      if (status === "running" && tool) return "ツール実行中: " + tool + "…";
      if (status === "running" || status === "merging") {
        return retryPhases[phase] || phases[phase] || states[status] || "";
      }
      return states[status] || "";
    };
    const initialLabel = labelFor({ status: job.status, phase: job.events?.at(-1)?.kind });
    const canStream = !document.hidden && typeof EventSource === "function" && active.has(job.status);
    const streamCtrl = (useStreaming && canStream)
      ? window.PetitChatMotion.createStreamingController(replyBox, initialLabel || "CLIに応答を依頼中…")
      : null;
    const update = (payload) => {
      const next = labelFor(payload);
      if (streamCtrl) {
        if (payload.draft) {
          streamCtrl.updateDraft(payload.draft);
        } else if (next) {
          streamCtrl.setPhase(next);
        }
      } else {
        if (element.textContent !== next) element.textContent = next;
      }
      if (options.onStatus && payload.status) options.onStatus(payload.status);
      if (trace && (payload.thought !== undefined || payload.activity !== undefined)) {
        trace.update(payload.thought, payload.activity);
      }
      if (replyBox && !streamCtrl) replyBox.classList.toggle("is-streaming-status", active.has(payload.status));
    };
    if (!streamCtrl) update({ status: job.status, phase: job.events?.at(-1)?.kind });
    if (!canStream) return;
    closeProgress(element);
    element.dataset.progressStream = "true";
    const stream = new EventSource("/api/coding/jobs/" + encodeURIComponent(job.id) + "/stream");
    let pendingDraft = null;
    let draftTimer = null;
    const flushDraft = () => {
      if (draftTimer !== null) {
        clearTimeout(draftTimer);
        draftTimer = null;
      }
      if (!pendingDraft) return;
      const next = pendingDraft;
      pendingDraft = null;
      update(next);
    };
    const scheduleDraft = (value) => {
      pendingDraft = value;
      if (draftTimer !== null) return;
      draftTimer = setTimeout(flushDraft, 120);
    };
    progressStreams.set(element, {
      stream,
      finish: () => {
        flushDraft();
        streamCtrl?.finish();
      },
    });
    ensureDisconnectObserver();
    const finishIfDone = (status) => {
      if (!active.has(status)) {
        flushDraft();
        if (replyBox) replyBox.classList.remove("is-streaming-status");
        closeProgress(element);
        notifyIsland();
        void refresh();
        return true;
      }
      return false;
    };
    const parseEvent = (event) => {
      try { return JSON.parse(event.data); }
      catch { return null; } // A malformed SSE event must not break later progress updates.
    };
    stream.addEventListener("progress", (event) => {
      const value = parseEvent(event);
      if (value) update(value);
      if (!value) return;
      finishIfDone(value.status);
    });
    stream.addEventListener("draft", (event) => {
      const value = parseEvent(event);
      if (!value) return;
      if (!active.has(value.status)) {
        pendingDraft = value;
        finishIfDone(value.status);
        return;
      }
      scheduleDraft(value);
    });
  }

  async function api(path, method = "GET", body) {
    const reading = method === "GET";
    if (reading && document.hidden) throw new DOMException("Develop is hidden", "AbortError");
    const response = await fetch("/api/coding" + path, {
      method, cache: "no-store", credentials: "same-origin",
      signal: reading ? foregroundReads.signal : undefined,
      headers: { "Content-Type": "application/json", "X-PETIT-Request": "1" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await response.json().catch((error) => {
      if (isCancelled(error)) throw error;
      return {};
    });
    if (!response.ok) {
      throw new Error(typeof data.detail === "string" ? data.detail : "処理を完了できませんでした。");
    }
    return data;
  }

  function append(parent, tag, value) {
    const element = document.createElement(tag);
    element.textContent = value;
    parent.append(element);
    return element;
  }

  function button(parent, label, onClick, onError) {
    const element = append(parent, "button", label);
    element.type = "button";
    element.addEventListener("click", async () => {
      element.disabled = true;
      try { await onClick(); }
      catch (error) { if (!isCancelled(error)) onError(error.message); }
      finally { element.disabled = false; }
    });
    return element;
  }

  function quotaText(item) {
    const percent = (value) => value == null ? "不明" : value + "%";
    return "5時間 " + percent(item?.five_hour) + " / 週次 " + percent(item?.weekly) +
      (item?.estimated ? "（PETIT内の推定）" : "");
  }

  const fileMarks = { added: "A", modified: "M", deleted: "D", file: "·" };
  const fileStatus = { added: "追加", modified: "変更", deleted: "削除", file: "ファイル" };

  function renderDiff(target, entry) {
    const untracked = entry.diff.startsWith("New file: ");
    const lines = entry.diff.replace(/\n$/, "").split("\n");
    const header = /^(diff --git |index |--- |\+\+\+ |new file mode|deleted file mode|old mode|new mode|similarity index|New file: )/;
    let inBody = untracked;
    for (const [index, line] of lines.entries()) {
      if (untracked && index === 0) continue;
      if (!untracked && !inBody) {
        if (line.startsWith("@@")) inBody = true;
        else if (header.test(line)) continue;
      }
      const row = append(target, "span", line || " ");
      row.className = "development-diff-line";
      if (untracked || line.startsWith("+")) row.dataset.kind = "add";
      else if (line.startsWith("-")) row.dataset.kind = "del";
      else if (line.startsWith("@@")) row.dataset.kind = "hunk";
    }
    if (!target.children.length) append(target, "span", entry.binary ? "バイナリファイルのため差分を表示できません。" : "表示できる差分はありません。").className = "development-diff-line";
    if (entry.truncated) append(target, "span", "（表示上限のため以降を省略）").className = "development-diff-line";
  }

  // File list first (which files, how much); a file's diff opens only when its row is clicked.
  function mountChanges(parent, job, onError, auto = false) {
    const section = append(parent, "section", "");
    section.className = "development-changes";
    const head = append(section, "div", "");
    head.className = "development-changes-head";
    append(head, "strong", "変更ファイル");
    const total = append(head, "span", auto ? "読み込み中…" : "");
    total.className = "development-changes-total";
    const list = append(section, "div", "");
    list.className = "development-changes-list";
    const changesUrl = "/jobs/" + encodeURIComponent(job.id) + "/changes";
    const load = async () => {
      const result = await api(changesUrl);
      if (!section.isConnected) return;
      const entries = result.entries;
      list.replaceChildren();
      opener?.remove();
      if (!entries.length) {
        total.textContent = "変更されたファイルはありません";
        return;
      }
      const sum = (key) => entries.reduce((value, entry) => value + (entry[key] || 0), 0);
      total.replaceChildren(entries.length + " ファイル");
      if (entries.some((entry) => entry.additions != null)) {
        append(total, "span", "+" + sum("additions")).dataset.kind = "add";
        append(total, "span", "−" + sum("deletions")).dataset.kind = "del";
      }
      for (const entry of entries) {
        const item = append(list, "div", "");
        item.className = "development-file";
        const row = append(item, "button", "");
        row.type = "button";
        row.className = "development-file-row";
        row.setAttribute("aria-expanded", "false");
        const mark = append(row, "span", fileMarks[entry.status] || "·");
        mark.className = "development-file-mark";
        mark.dataset.status = entry.status;
        mark.title = fileStatus[entry.status] || entry.status;
        const slash = entry.path.lastIndexOf("/") + 1;
        const name = append(row, "span", "");
        name.className = "development-file-path";
        if (slash) append(name, "span", entry.path.slice(0, slash)).className = "development-file-dir";
        append(name, "strong", entry.path.slice(slash));
        const stat = append(row, "span", "");
        stat.className = "development-file-stat";
        if (entry.additions != null) {
          append(stat, "span", "+" + entry.additions).dataset.kind = "add";
          append(stat, "span", "−" + entry.deletions).dataset.kind = "del";
        }
        if (!entry.has_diff) { row.disabled = true; continue; }
        append(row, "span", "›").className = "development-file-chevron";
        let pane;
        row.addEventListener("click", async () => {
          if (pane) {
            pane.hidden = !pane.hidden;
            row.setAttribute("aria-expanded", String(!pane.hidden));
            return;
          }
          row.disabled = true;
          row.setAttribute("aria-busy", "true");
          try {
            const detail = await api(changesUrl + "/file?path=" + encodeURIComponent(entry.path));
            if (!row.isConnected) return;
            pane = append(item, "pre", "");
            pane.className = "development-file-diff";
            renderDiff(pane, detail);
            row.setAttribute("aria-expanded", "true");
          } catch (error) {
            if (!isCancelled(error)) onError(error.message);
          } finally {
            row.disabled = false;
            row.removeAttribute("aria-busy");
          }
        });
      }
    };
    let opener = null;
    const showLoadButton = () => {
      opener = button(head, "変更ファイルを見る", load, onError);
    };
    if (auto) load().catch((error) => {
      if (!section.isConnected) return;
      total.textContent = "";
      showLoadButton();
      if (!isCancelled(error)) onError(error.message);
    });
    else showLoadButton();
    return section;
  }

  function notifyIsland() {
    void window.PetitIslandStatus?.refresh?.();
  }

  function createGoalEditor(job, { onSaved, onCancel }) {
    const form = document.createElement("form");
    form.className = "development-goal-editor";
    const textarea = document.createElement("textarea");
    textarea.className = "development-goal-editor-input";
    textarea.rows = 3;
    textarea.maxLength = 8000;
    textarea.value = job.goal || "";
    textarea.setAttribute("aria-label", "順番待ちの依頼テキストを編集");
    const controls = document.createElement("div");
    controls.className = "development-goal-editor-actions";
    const saveBtn = document.createElement("button");
    saveBtn.type = "submit";
    saveBtn.className = "development-primary";
    saveBtn.textContent = "保存";
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.textContent = "キャンセル";
    const status = document.createElement("p");
    status.className = "development-goal-editor-status";
    status.setAttribute("role", "status");
    controls.append(saveBtn, cancelBtn);
    form.append(textarea, controls, status);

    const submitEdit = async () => {
      const nextGoal = textarea.value.trim();
      if (!nextGoal) {
        status.textContent = "依頼内容を入力してください。";
        textarea.focus();
        return;
      }
      saveBtn.disabled = true;
      cancelBtn.disabled = true;
      textarea.disabled = true;
      status.textContent = "保存中…";
      try {
        await api("/jobs/" + encodeURIComponent(job.id), "PATCH", { goal: nextGoal });
        await onSaved();
      } catch (error) {
        status.textContent = error.message || "更新に失敗しました。";
        saveBtn.disabled = false;
        cancelBtn.disabled = false;
        textarea.disabled = false;
        textarea.focus();
      }
    };

    form.addEventListener("submit", (event) => {
      event.preventDefault();
      void submitEdit();
    });
    textarea.addEventListener("keydown", (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
        event.preventDefault();
        void submitEdit();
      } else if (event.key === "Escape") {
        event.preventDefault();
        onCancel();
      }
    });
    cancelBtn.addEventListener("click", () => onCancel());
    return { form, textarea };
  }

  function card(box, job, refresh, compact = false, external = false) {
    box.replaceChildren();
    delete box.dataset.editingGoal;
    box.dataset.job = job.id;
    box.className = "coding-job";
    const route = "/jobs/" + encodeURIComponent(job.id);
    const info = append(box, "p", states[job.status] || job.status);
    info.className = "job-status";
    if (compact || !box.closest(".development-thread-turn")) watchProgress(info, job, refresh);
    const goalEl = append(box, "h3", job.goal);
    const selection = job.selection;
    append(box, "p", [job.repository || "PC全体", selection?.label || job.provider, job.model,
      selection?.effort, selection ? quotaText(selection.quota) : ""].filter(Boolean).join(" / "));
    if (job.base_commit) append(box, "p", "開始コミット " + job.base_commit.slice(0, 12));
    if (job.workspace) append(box, "p", "作業場所 " + job.workspace + (job.branch ? " / " + job.branch : ""));
    if (job.error) append(box, "p", job.error);
    if (job.summary) append(box, "p", job.summary);
    const actions = append(box, "div", "");
    actions.className = "actions";
    const notice = append(box, "p", "");
    notice.setAttribute("role", "status");
    const onError = (message) => { notice.textContent = message; };
    const decide = (path, label, parent = actions, className = "") => {
      const btn = button(parent, label, async () => {
        await api(route + path, "POST");
        notifyIsland();
        await refresh();
      }, onError);
      if (className) btn.className = className;
      return btn;
    };
    if (job.status === "proposed") {
      decide("/approve", "この内容で開発を依頼する");
      decide("/cancel", "キャンセル");
    } else if (active.has(job.status) || job.status === "waiting_approval") {
      if (job.status === "queued" && !job.cancel_requested && !compact && !external) {
        const editBtn = append(actions, "button", "依頼を編集");
        editBtn.type = "button";
        editBtn.addEventListener("click", () => {
          if (box.dataset.editingGoal === "true") return;
          box.dataset.editingGoal = "true";
          editBtn.disabled = true;
          const { form, textarea } = createGoalEditor(job, {
            onSaved: async () => {
              delete box.dataset.editingGoal;
              await refresh();
            },
            onCancel: () => {
              delete box.dataset.editingGoal;
              form.replaceWith(goalEl);
              editBtn.disabled = false;
            },
          });
          goalEl.replaceWith(form);
          textarea.focus();
          textarea.setSelectionRange(textarea.value.length, textarea.value.length);
        });
      }
      decide("/cancel", job.cancel_requested ? "取消要求済み" : "ジョブを止める").disabled = Boolean(job.cancel_requested);
    }
    if ((job.status === "ready_for_review" || job.status === "merged_for_review") && !compact && !external) {
      if (job.merge_ready) {
        button(actions, "CI確認後マージ", async () => {
          await api(route + "/merge", "POST");
          notifyIsland();
          await refresh();
        }, onError).className = "development-primary";
      }
      button(actions, "レビュー完了", async () => {
        await api(route + "/complete", "POST");
        notifyIsland();
        await refresh();
      }, onError);
    }
    if (compact) {
      const link = append(box, "a", "Developで開発ジョブを確認");
      link.href = "/static/universe.html?view=development";
    } else {
      const testLabel = { not_run: "未実施", not_verified: "CLIの報告を参照", passed: "成功", failed: "失敗" };
      const staticChecks = job.checks?.static;
      const staticLabel = Array.isArray(staticChecks) ? "Core静的チェック " +
        (staticChecks.every(check => check.ok) ? "成功" : "失敗") + " / " : "";
      append(box, "p", staticLabel + "コマンド検証 " + (testLabel[job.tests] || "不明") + " / 実アプリ動作 未確認");
      if (job.workspace && !external) mountChanges(box, job, onError);
      const details = append(box, "details", "");
      append(details, "summary", "進捗・チェック結果");
      append(details, "pre", job.events.map(formatEventLine).join("\n") +
        "\n" + JSON.stringify(job.checks, null, 2));
    }
    for (const item of job.actions || []) {
      const panel = append(box, "section", "");
      const isPending = item.status === "proposed" && job.status === "waiting_approval";
      panel.className = isPending ? "development-action development-action--pending" : "development-action";
      const params = item.parameters;
      append(panel, "h4", (isPending ? "⚠️ PC操作の承認が必要です · " : "PC操作の確認 · ") + operations[item.operation]);
      const summary = item.operation === "command"
        ? { 実行フォルダ: params.path, コマンド: (params.argv || []).join(" ") }
        : { 対象: params.path, 移動先: params.destination, 作業ファイル: params.source };
      append(panel, "pre", JSON.stringify(summary, null, 2));
      if (isPending) {
        if (item.operation === "command" && item.whitelist_candidate) {
          const hint = append(panel, "p", `「今後も許可」を選ぶと、種別 (${item.whitelist_candidate}) がホワイトリストに追加され、次回から確認なしで実行されます。`);
          hint.className = "development-action-hint";
        }
        if (item.operation === "write") {
          const previewBtn = button(panel, "書き込み内容を見る", async () => {
            const result = await api(route + "/actions/" + item.id + "/preview");
            const preview = panel.querySelector(".diff") || append(panel, "pre", "");
            preview.className = "diff";
            preview.textContent = result.preview;
          }, onError);
          previewBtn.className = "development-btn";
        }
        const btnWrap = append(panel, "div", "");
        btnWrap.className = "development-action-buttons";
        decide("/actions/" + item.id + "/approve", "今回だけ許可して実行", btnWrap, "development-btn development-btn--primary");
        if (item.operation === "command") {
          decide("/actions/" + item.id + "/approve_always", "今後も許可して実行（ホワイトリストに追加）", btnWrap, "development-btn development-btn--whitelist");
        }
        decide("/actions/" + item.id + "/reject", "拒否する", btnWrap, "development-btn development-btn--danger");
      } else {
        const actionState = { proposed: "準備中", running: "実行中", applied: "実行済み", rejected: "拒否・取消",
          expired: "期限切れ", unknown: "結果不明・要確認" };
        append(panel, "p", actionState[item.status] || item.status);
      }
    }
  }

  const mounted = new Map();

  function attachProposal(parent, id) {
    if (!/^[a-f0-9]{32}$/.test(id || "")) return;
    const box = append(parent, "section", "");
    const route = "/jobs/" + id;
    let timer, signature, refreshing = false;
    const stop = () => clearTimeout(timer);
    async function refresh() {
      stop();
      if (document.hidden || refreshing || !box.isConnected) return;
      refreshing = true;
      let continuePolling = false;
      try {
        const job = await api(route);
        if (!box.isConnected) return;
        const next = JSON.stringify(job);
        const needsStream = active.has(job.status) && !box.querySelector("[data-progress-stream]");
        if (signature !== next || needsStream) { signature = next; card(box, job, refresh, true); }
        continuePolling = active.has(job.status) || ["proposed", "waiting_approval"].includes(job.status);
        const list = $("development-jobs");
        if (list && !list.closest("[hidden]")) void refreshJobs();
      } catch (error) {
        if (isCancelled(error)) continuePolling = true;
        else box.textContent = error.message;
      } finally {
        refreshing = false;
        if (!continuePolling) {
          proposalPolls.delete(box);
          stopDisconnectObserverIfIdle();
        } else if (!document.hidden) timer = setTimeout(refresh, 3000);
      }
    }
    proposalPolls.set(box, { stop, refresh });
    ensureDisconnectObserver();
    void refresh();
  }

  window.PetitDevelopment = { attachProposal };
  const form = $("development-request");
  if (!form) return;
  const devPromptBox = (form.elements.goal && window.PetitChatMotion)
    ? window.PetitChatMotion.createPromptBox({
        form,
        textarea: form.elements.goal,
        submitBtn: form.querySelector('[type="submit"]'),
        minHeight: 84,
        maxHeight: 220,
        enableMorph: false,
      })
    : null;
  let justSubmittedThreadId = null;
  const composer = $("development-composer");
  const folders = $("development-roots");
  const notice = $("development-job-notice");
  const panel = form.closest("[data-view-panel]");
  const legacy = $("development-legacy-jobs");
  const advanced = $("development-advanced");
  const jobs = $("development-jobs");
  const levels = {
    home: $("development-home"), repo: $("development-repo-view"), thread: $("development-thread-view"),
  };
  const report = (message) => { notice.textContent = message || ""; };
  const timestamp = (value) => {
    const date = Date.parse(value || "");
    return Number.isFinite(date) ? new Date(date).toLocaleString("ja-JP") : "時刻不明";
  };
  const statusLabel = (status, job = null) => {
    if (status === "completed" && job?.pr?.state === "MERGED") return "マージ済み";
    return states[status] || status || "未開始";
  };
  const isMergedJob = (job) => Boolean(job && job.status === "completed" && job.pr?.state === "MERGED");
  const shorten = (value, limit = 140) => String(value || "").slice(0, limit);
  const empty = (parent, message) => parent.replaceChildren(append(document.createDocumentFragment(), "p", message));
  let repositories = [];
  let currentView = "home";
  let currentRepo = "";
  let currentThread = null;
  let requestId;
  let newThreadId;
  let updatingJobs = false;
  let updatingUsage = false;
  let lastUsage = 0;
  let workspaceLoading = false;
  let threadRequestSeq = 0;
  let openingThread = false;
  let checkingThreadRevision = false;
  const developVisible = () => !panel.hidden && !document.hidden;
  let syncedModelThreadId = null;
  let syncedModelJobId = null;
  let modelSelectionTouched = false;

  function autoOptionLabel(latest = null) {
    if (currentView === "thread" && latest) {
      const wasHydrogen = latest.selection?.model_key === "antigravity_hydrogen"
        || (latest.provider === "antigravity_cli" && /^gemini-4-hydrogen(?:-|$)/.test(latest.model || ""));
      const label = wasHydrogen ? "Antigravity Helium" : (latest.selection?.label || latest.provider || "");
      if (label) return "自動（継続: " + label + "）";
    }
    return "自動（残量優先）";
  }

  function updateAutoModelOption(latest = null) {
    const autoOpt = form.elements.model_key?.querySelector('option[value="auto"]');
    if (autoOpt) autoOpt.textContent = autoOptionLabel(latest);
  }

  function syncThreadComposerDefaults(data, threadChanged) {
    const jobsList = Array.isArray(data?.jobs) ? data.jobs : [];
    const latest = jobsList[jobsList.length - 1] || null;
    updateAutoModelOption(latest);
    const threadId = data?.thread_id || null;
    const latestJobId = latest?.id || null;
    if (threadChanged) modelSelectionTouched = false;
    if (!modelSelectionTouched && (threadChanged || syncedModelThreadId !== threadId || syncedModelJobId !== latestJobId)) {
      if (form.elements.model_key) form.elements.model_key.value = "auto";
      if (form.elements.effort) {
        const effort = latest?.selection?.effort;
        form.elements.effort.value = effort && ["low", "medium", "high"].includes(effort) ? effort : "medium";
      }
      syncedModelThreadId = threadId;
      syncedModelJobId = latestJobId;
    }
  }

  function moveComposer(slot, repo = "") {
    if (composer.parentElement !== slot) {
      slot.append(composer);
    }
    form.elements.repository.value = repo;
    form.elements.repository.disabled = currentView === "thread" || currentView === "repo";
    if (currentView === "thread") {
      form.querySelector('[type="submit"]').textContent = "この会話で続ける";
    } else {
      form.querySelector('[type="submit"]').textContent = "開発を始める";
    }
  }

  function scrollToThreadComposer() {
    const compose = $("development-thread-compose");
    if (!compose || compose.offsetParent === null) {
      window.scrollTo({ top: 0, left: 0, behavior: "instant" });
      return;
    }
    const marginBottom = Number.parseFloat(window.getComputedStyle(compose).scrollMarginBottom) || 0;
    const composeBottomDoc = compose.getBoundingClientRect().bottom + window.scrollY;
    if (composeBottomDoc <= window.innerHeight - marginBottom) {
      window.scrollTo({ top: 0, left: 0, behavior: "instant" });
      return;
    }
    compose.scrollIntoView({ behavior: "instant", block: "end" });
  }

  function scrollViewToDefaultPosition(view = currentView) {
    if (!panel || panel.hidden) return;
    if (view === "thread") {
      scrollToThreadComposer();
      return;
    }
    window.scrollTo({ top: 0, left: 0, behavior: "instant" });
  }

  const VIEW_DEPTH = { home: 0, repo: 1, thread: 2 };

  function animateViewEnter(element, direction = "fade") {
    if (!element || element.hidden) return;
    if (window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches) return;
    element.classList.remove("is-view-entering");
    element.dataset.transitionDir = direction;
    void element.offsetWidth;
    element.classList.add("is-view-entering");
    element.addEventListener("animationend", () => {
      element.classList.remove("is-view-entering");
    }, { once: true });
  }

  function renderLoadingState(target, message = "読み込み中…") {
    if (!target) return;
    const box = document.createElement("div");
    box.className = "development-loading-state";
    box.setAttribute("role", "status");
    box.setAttribute("aria-live", "polite");
    const spinner = document.createElement("span");
    spinner.className = "development-loading-spinner";
    spinner.setAttribute("aria-hidden", "true");
    const text = document.createElement("span");
    text.textContent = message;
    box.append(spinner, text);
    target.replaceChildren(box);
  }

  function show(view) {
    const prevView = currentView;
    currentView = view;
    for (const [name, element] of Object.entries(levels)) element.hidden = name !== view;
    const slot = view === "home" ? $("development-home-compose")
      : view === "repo" ? $("development-repo-compose") : $("development-thread-compose");
    moveComposer(slot, view === "home" ? "" : currentRepo);
    if (prevView !== view) {
      const prevDepth = VIEW_DEPTH[prevView] ?? 0;
      const nextDepth = VIEW_DEPTH[view] ?? 0;
      const dir = nextDepth > prevDepth ? "forward" : nextDepth < prevDepth ? "back" : "fade";
      animateViewEnter(levels[view], dir);
    }
    if (view !== "thread") {
      updateAutoModelOption(null);
      if (openingThread) { threadRequestSeq += 1; openingThread = false; }
      if (prevView === "thread") {
        closeStreamsIn(levels.thread);
        syncedModelThreadId = null;
        syncedModelJobId = null;
        modelSelectionTouched = false;
        if (form.elements.model_key) form.elements.model_key.value = "auto";
        if (form.elements.effort) form.elements.effort.value = "medium";
      }
      scrollViewToDefaultPosition(view);
    }
  }

  const attentionPriority = {
    waiting_approval: 0, running: 1, queued: 2, proposed: 3, ready_for_review: 4, merged_for_review: 5, checks_failed: 6,
  };
  const VISIBLE_THREAD_LIMIT = 5;
  const INITIAL_VISIBLE_JOBS = 8;
  const expandedThreadGroups = new Set();
  const expandedHistoryThreads = new Set();
  const isActiveThread = (item) => active.has(item?.latest_job?.status);

  function partitionVisibleThreads(threads, { limit = VISIBLE_THREAD_LIMIT, hoistActive = true } = {}) {
    const items = Array.isArray(threads) ? threads : [];
    if (hoistActive) {
      const activeItems = [];
      const restItems = [];
      for (const item of items) {
        if (isActiveThread(item)) activeItems.push(item);
        else restItems.push(item);
      }
      const remainingSlots = Math.max(0, limit - activeItems.length);
      return {
        visible: [...activeItems, ...restItems.slice(0, remainingSlots)],
        overflow: restItems.slice(remainingSlots),
      };
    }
    const visible = [];
    const overflow = [];
    for (const item of items) {
      if (visible.length < limit || isActiveThread(item)) visible.push(item);
      else overflow.push(item);
    }
    return { visible, overflow };
  }

  function threadListSignature(threads, groupKey, options) {
    return JSON.stringify([
      groupKey,
      Boolean(options.showRepository),
      options.hoistActive !== false,
      groupKey ? expandedThreadGroups.has(groupKey) : false,
      (threads || []).map((item) => [
        item.thread_id, item.title || "", item.repository || "", item.triage_status || "",
        item.updated_at || "", item.job_count || 0,
        item.latest_job?.id || "", item.latest_job?.status || "",
        item.latest_job?.updated_at || "", item.latest_job?.review_category || "",
        Boolean(item.latest_job?.review_stale), item.latest_job?.pr?.state || "",
        item.latest_job?.pre_review_action || "",
      ]),
    ]);
  }

  function renderCollapsibleThreadList(threads, target, options = {}) {
    if (!target || !target.isConnected) return;
    const groupKey = options.groupKey || target.id || "";
    const sig = threadListSignature(threads, groupKey, options);
    if (target.dataset.listSig === sig) return;
    target.dataset.listSig = sig;
    target.replaceChildren();
    const { visible, overflow } = partitionVisibleThreads(threads, {
      limit: VISIBLE_THREAD_LIMIT,
      hoistActive: options.hoistActive !== false,
    });
    for (const item of visible) threadCard(target, item, options);
    if (!overflow.length) return;

    const details = append(target, "details", "");
    details.className = "development-threads-more";
    if (groupKey && expandedThreadGroups.has(groupKey)) details.open = true;

    const summary = append(details, "summary", "");
    const label = append(summary, "span", "");
    const countBadge = append(summary, "span", overflow.length + "件");
    countBadge.className = "development-threads-more-count";
    const list = append(details, "div", "");
    list.className = "development-thread-list development-threads-more-list";
    let populated = false;
    const populateOverflow = () => {
      if (populated) return;
      populated = true;
      for (const item of overflow) threadCard(list, item, options);
    };
    const syncSummary = () => {
      label.textContent = details.open ? "過去のスレッドを折りたたむ" : "過去のスレッドを表示";
    };
    syncSummary();
    if (details.open) populateOverflow();
    details.addEventListener("toggle", () => {
      if (groupKey) {
        if (details.open) expandedThreadGroups.add(groupKey);
        else expandedThreadGroups.delete(groupKey);
      }
      if (details.open) populateOverflow();
      syncSummary();
    });
  }

  function repoLabel(repository) {
    if (!repository) return "PC全体";
    const found = repositories.find((item) => item.path === repository);
    if (found?.name) return found.name;
    const parts = String(repository).split(/[\\/]/).filter(Boolean);
    return parts.at(-1) || repository;
  }

  const triageLabels = { review_later: "あとで確認", completed: "完了" };
  let activeContextMenu = null;

  function svgIcon(pathData) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.9");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("class", "development-context-icon");
    const path = document.createElementNS(ns, "path");
    path.setAttribute("d", pathData);
    svg.appendChild(path);
    return svg;
  }

  function closeThreadContextMenu() {
    if (!activeContextMenu) return;
    const { backdrop, menu, cleanup } = activeContextMenu;
    activeContextMenu = null;
    cleanup();
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
    if (reduced) {
      backdrop.remove();
      menu.remove();
      return;
    }
    backdrop.dataset.closing = "true";
    menu.dataset.closing = "true";
    window.setTimeout(() => {
      backdrop.remove();
      menu.remove();
    }, 150);
  }

  async function mutateThread(threadId, method, body) {
    return api("/threads/" + encodeURIComponent(threadId), method, body);
  }

  function openThreadContextMenu(data, anchor = {}) {
    closeThreadContextMenu();
    const triage = data.triage_status || "active";
    const backdrop = document.createElement("div");
    backdrop.className = "development-context-backdrop";

    const menu = document.createElement("div");
    menu.className = "development-context-menu";
    menu.setAttribute("role", "menu");
    menu.setAttribute("aria-label", (data.title || "開発チャット") + "の操作メニュー");

    const header = append(menu, "div", "");
    header.className = "development-context-header";
    const titleEl = append(header, "span", data.title || "名称未設定の開発チャット");
    titleEl.className = "development-context-title";
    const subEl = append(header, "span", [
      repoLabel(data.repository),
      statusLabel(data.latest_job?.status),
    ].filter(Boolean).join(" · "));
    subEl.className = "development-context-sub";

    const list = append(menu, "div", "");
    list.className = "development-context-list";

    let itemIndex = 0;
    const addMenuItem = ({ label, iconPath, active = false, danger = false, onSelect }) => {
      const btn = append(list, "button", "");
      btn.type = "button";
      btn.className = "development-context-item" + (danger ? " development-context-item--danger" : "");
      btn.setAttribute("role", "menuitem");
      btn.style.setProperty("--item-index", String(itemIndex++));
      if (active) btn.dataset.active = "true";
      btn.appendChild(svgIcon(iconPath));
      const textSpan = append(btn, "span", label);
      btn.addEventListener("click", () => void onSelect(btn, textSpan));
      return btn;
    };

    const refreshAfterAction = async () => {
      if (currentThread?.thread_id === data.thread_id) {
        await openThread(data.thread_id);
      }
      await refreshWorkspace();
    };

    const isReviewLater = triage === "review_later";
    addMenuItem({
      label: isReviewLater ? "あとで確認を外す" : "あとで確認",
      iconPath: "M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z",
      active: isReviewLater,
      onSelect: async () => {
        closeThreadContextMenu();
        try {
          await mutateThread(data.thread_id, "PATCH", {
            triage_status: isReviewLater ? "active" : "review_later",
          });
          await refreshAfterAction();
        } catch (error) { report(error.message); }
      },
    });

    const isCompleted = triage === "completed";
    addMenuItem({
      label: isCompleted ? "未完了に戻す" : "完了",
      iconPath: "M20 6 9 17l-5-5",
      active: isCompleted,
      onSelect: async () => {
        closeThreadContextMenu();
        try {
          await mutateThread(data.thread_id, "PATCH", {
            triage_status: isCompleted ? "active" : "completed",
          });
          await refreshAfterAction();
        } catch (error) { report(error.message); }
      },
    });

    addMenuItem({
      label: "スレッド名変更",
      iconPath: "M12 20h9M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z",
      onSelect: () => {
        list.replaceChildren();
        const form = append(list, "form", "");
        form.className = "development-context-rename";
        const input = append(form, "input", "");
        input.type = "text";
        input.maxLength = 160;
        input.placeholder = "スレッドのタイトル";
        input.value = data.title || "";
        const actions = append(form, "div", "");
        actions.className = "development-context-rename-actions";
        const cancelBtn = append(actions, "button", "キャンセル");
        cancelBtn.type = "button";
        cancelBtn.addEventListener("click", closeThreadContextMenu);
        const saveBtn = append(actions, "button", "保存");
        saveBtn.type = "submit";
        form.addEventListener("submit", async (event) => {
          event.preventDefault();
          saveBtn.disabled = true;
          try {
            await mutateThread(data.thread_id, "PATCH", { title: input.value });
            closeThreadContextMenu();
            await refreshAfterAction();
          } catch (error) {
            saveBtn.disabled = false;
            report(error.message);
          }
        });
        window.setTimeout(() => { input.focus(); input.select(); }, 20);
      },
    });

    const divider = append(list, "div", "");
    divider.className = "development-context-divider";

    let confirmDelete = false;
    addMenuItem({
      label: "削除",
      iconPath: "M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6",
      danger: true,
      onSelect: async (btn, textSpan) => {
        if (!confirmDelete) {
          confirmDelete = true;
          btn.dataset.confirm = "true";
          textSpan.textContent = "もう一度押して削除";
          return;
        }
        closeThreadContextMenu();
        if (anchor.card?.isConnected) anchor.card.dataset.removing = "true";
        try {
          await mutateThread(data.thread_id, "DELETE");
          if (currentThread?.thread_id === data.thread_id) {
            currentThread = null;
            newThreadId = undefined;
            show(currentRepo ? "repo" : "home");
          }
          window.setTimeout(() => void refreshWorkspace(), 180);
        } catch (error) {
          if (anchor.card?.isConnected) delete anchor.card.dataset.removing;
          report(error.message);
        }
      },
    });

    document.body.append(backdrop, menu);

    const rect = menu.getBoundingClientRect();
    const cardRect = anchor.card?.getBoundingClientRect?.();
    const rawX = typeof anchor.x === "number" && anchor.x > 0
      ? anchor.x - rect.width * 0.5
      : (cardRect ? cardRect.left + cardRect.width * 0.5 - rect.width * 0.5 : 16);
    const rawY = typeof anchor.y === "number" && anchor.y > 0
      ? anchor.y + 10
      : (cardRect ? cardRect.bottom + 8 : 64);
    const left = Math.max(12, Math.min(rawX, window.innerWidth - rect.width - 12));
    const fitsBelow = rawY + rect.height + 12 <= window.innerHeight;
    const top = fitsBelow
      ? Math.max(12, rawY)
      : Math.max(12, (typeof anchor.y === "number" && anchor.y > 0 ? anchor.y : (cardRect?.top || window.innerHeight * 0.5)) - rect.height - 10);
    menu.style.left = left + "px";
    menu.style.top = top + "px";
    const originX = typeof anchor.x === "number" && anchor.x > 0 ? Math.max(12, Math.min(rect.width - 12, anchor.x - left)) : rect.width * 0.5;
    menu.style.setProperty("--menu-origin-x", originX + "px");
    menu.style.setProperty("--menu-origin-y", fitsBelow ? "0%" : "100%");

    const onKeyDown = (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        closeThreadContextMenu();
      }
    };
    const onResize = () => closeThreadContextMenu();
    backdrop.addEventListener("click", closeThreadContextMenu);
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("resize", onResize);

    activeContextMenu = {
      backdrop,
      menu,
      cleanup: () => {
        window.removeEventListener("keydown", onKeyDown);
        window.removeEventListener("resize", onResize);
      },
    };
    const firstItem = menu.querySelector(".development-context-item");
    firstItem?.focus({ preventScroll: true });
  }

  function attachThreadLongPress(control, data) {
    let pressTimer = 0;
    let holdVisualTimer = 0;
    let startX = 0;
    let startY = 0;
    let suppressClick = false;

    const clearTimers = () => {
      if (pressTimer) { window.clearTimeout(pressTimer); pressTimer = 0; }
      if (holdVisualTimer) { window.clearTimeout(holdVisualTimer); holdVisualTimer = 0; }
      delete control.dataset.pressing;
    };

    control.addEventListener("pointerdown", (event) => {
      if (event.pointerType === "mouse" && event.button !== 0) return;
      clearTimers();
      suppressClick = false;
      startX = event.clientX;
      startY = event.clientY;
      holdVisualTimer = window.setTimeout(() => {
        control.dataset.pressing = "true";
      }, 110);
      pressTimer = window.setTimeout(() => {
        clearTimers();
        suppressClick = true;
        control.dataset.popped = "true";
        window.setTimeout(() => { delete control.dataset.popped; }, 380);
        navigator.vibrate?.(12);
        openThreadContextMenu(data, { x: startX, y: startY, card: control });
      }, 470);
    });

    control.addEventListener("pointermove", (event) => {
      if (!pressTimer) return;
      if (Math.hypot(event.clientX - startX, event.clientY - startY) > 10) {
        clearTimers();
      }
    });

    control.addEventListener("pointerup", clearTimers);
    control.addEventListener("pointercancel", clearTimers);
    control.addEventListener("pointerleave", clearTimers);

    control.addEventListener("contextmenu", (event) => {
      event.preventDefault();
      clearTimers();
      openThreadContextMenu(data, { x: event.clientX, y: event.clientY, card: control });
    });

    control.addEventListener("keydown", (event) => {
      if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) {
        event.preventDefault();
        openThreadContextMenu(data, { card: control });
      }
    });

    control.addEventListener("click", (event) => {
      if (suppressClick) {
        event.preventDefault();
        event.stopImmediatePropagation();
        suppressClick = false;
      }
    }, true);
  }

  function threadCard(parent, data, options = {}) {
    const latest = data.latest_job;
    const status = latest?.status || "";
    const triage = data.triage_status || "active";
    const isRunning = active.has(status);
    const needsAttention = Object.hasOwn(attentionPriority, status);
    const isMerged = isMergedJob(latest);
    const control = append(parent, "button", "");
    control.type = "button";
    control.className = "development-thread-card";
    if (isRunning) {
      control.dataset.active = "true";
      control.dataset.status = status;
    } else if (needsAttention) {
      control.dataset.attention = "true";
      control.dataset.status = status;
    } else if (isMerged) {
      control.dataset.merged = "true";
    }
    if (triage !== "active") {
      control.dataset.triage = triage;
    }
    const head = append(control, "div", "");
    head.className = "development-thread-card-head";
    append(head, "strong", data.title || "名称未設定の開発チャット");
    if (isRunning || needsAttention || isMerged || triageLabels[triage]) {
      const badges = append(head, "div", "");
      badges.className = "development-thread-badges";
      if (triageLabels[triage]) {
        const triageBadge = append(badges, "span", triageLabels[triage]);
        triageBadge.className = "development-triage-badge";
        triageBadge.dataset.triage = triage;
      }
      if (isRunning) {
        const icon = status === "running" ? "▶ " : "… ";
        const activeBadge = append(badges, "span", icon + statusLabel(status, latest));
        activeBadge.className = "development-active-badge";
        activeBadge.dataset.status = status;
      } else if (needsAttention) {
        const icon = (status === "ready_for_review" || status === "merged_for_review") ? "✓ " : "⚠ ";
        const badge = append(badges, "span", icon + statusLabel(status, latest));
        badge.className = "development-attention-badge";
        badge.dataset.status = status;
      } else if (isMerged) {
        const mergedBadge = append(badges, "span", "✓ マージ済み");
        mergedBadge.className = "development-merged-badge";
        if (latest?.pr?.number) mergedBadge.title = "PR #" + latest.pr.number + " マージ済み";
      }
    }
    const meta = append(control, "span", [
      options.showRepository ? repoLabel(data.repository) : null,
      latest?.provider || "CLI未選択",
      statusLabel(latest?.status, latest),
      timestamp(latest?.updated_at || data.created_at),
    ].filter(Boolean).join(" · "));
    meta.className = "development-muted";
    const preview = append(control, "span", shorten(latest?.latest_message || "まだ開発依頼はありません。"));
    preview.className = "development-thread-preview";
    attachThreadLongPress(control, data);
    control.addEventListener("click", () => void openThread(data.thread_id, {
      title: data.title || "",
      repository: data.repository || "",
      control,
    }));
  }

  function renderAttentionThreads(threads) {
    const section = $("development-attention-section");
    const target = $("development-attention-threads");
    const count = $("development-attention-count");
    if (!section || !target) return;
    const items = (threads || [])
      .filter((item) => Object.hasOwn(attentionPriority, item.latest_job?.status))
      .sort((a, b) => {
        const diff = attentionPriority[a.latest_job.status] - attentionPriority[b.latest_job.status];
        if (diff !== 0) return diff;
        const ta = Date.parse(a.latest_job?.updated_at || a.created_at || "") || 0;
        const tb = Date.parse(b.latest_job?.updated_at || b.created_at || "") || 0;
        return tb - ta;
      });
    target.replaceChildren();
    section.hidden = items.length === 0;
    if (count) count.textContent = items.length ? items.length + "件" : "";
    renderCollapsibleThreadList(items, target, { showRepository: true, groupKey: "attention", hoistActive: false });
  }

  function renderThreadList(threads, target, groupKey = "") {
    if (!target || !target.isConnected) return;
    target.replaceChildren();
    if (!threads.length) {
      empty(target, "開発チャットはまだありません。上の入力欄から始められます。");
      return;
    }
    renderCollapsibleThreadList(threads, target, { groupKey: groupKey || target.id || "" });
  }

  async function loadThreads(repository, target) {
    const response = await api("/threads?repository=" + encodeURIComponent(repository));
    renderThreadList(response.threads, target, "repo:" + repository);
  }

  function repositoryActivityLevel(count) {
    const n = Number(count) || 0;
    if (n <= 0) return 0;
    if (n === 1) return 1;
    if (n <= 3) return 2;
    if (n <= 6) return 3;
    return 4;
  }

  function repositoriesSignature(items) {
    return JSON.stringify((items || []).map((root) => [
      root.path || "", root.name || "", root.mode || "", root.branch || "",
      root.changed, root.thread_count || 0, root.today_job_count || 0,
      root.error || "", (root.extra_folders || []).length,
      root.latest_job?.id || "", root.latest_job?.status || "",
      root.latest_job?.updated_at || "", root.latest_job?.pr?.state || "",
    ]));
  }

  function renderRepositories() {
    const list = $("development-repositories");
    $("development-repository-count").textContent = repositories.length + "件";
    const sig = repositoriesSignature(repositories);
    if (list.dataset.repoSig === sig) return;
    list.dataset.repoSig = sig;
    list.replaceChildren();
    if (!repositories.length) {
      empty(list, "登録済みフォルダはありません。下の「管理・旧ジョブ履歴・診断」から追加できます。");
      return;
    }
    for (const root of repositories) {
      const control = append(list, "button", "");
      control.type = "button";
      control.className = "development-repository-card";
      const todayJobs = Math.max(0, Number(root.today_job_count) || 0);
      const level = repositoryActivityLevel(todayJobs);
      control.dataset.activityLevel = String(level);
      if (todayJobs > 0) {
        control.title = `今日の開発: ${todayJobs}件`;
      }
      const heading = append(control, "strong", root.name || root.path);
      const arrow = append(heading, "span", " ›");
      arrow.setAttribute("aria-hidden", "true");
      append(control, "span", shorten(root.path, 160)).className = "development-muted";
      const parts = [
        root.mode === "git" ? "Git" : "フォルダ",
        root.branch || (root.error ? "取得失敗" : "ブランチ不明"),
        root.changed == null ? "変更 未確認" : "変更 " + root.changed + "件",
        "会話 " + root.thread_count + "件",
      ];
      if (todayJobs > 0) {
        parts.push("今日 " + todayJobs + "件");
      }
      if ((root.extra_folders || []).length) {
        parts.push("追加フォルダ " + root.extra_folders.length + "件");
      }
      append(control, "span", parts.join(" · ")).className = "development-repository-meta";
      if (root.latest_job) append(control, "span",
        shorten(root.latest_job.summary || root.latest_job.goal, 120) +
        " / " + statusLabel(root.latest_job.status, root.latest_job)).className = "development-thread-preview";
      if (root.error) append(control, "span", root.error).className = "development-muted";
      control.disabled = Boolean(root.error);
      control.addEventListener("click", () => void openRepository(root.path, control));
    }
  }

  async function refreshWorkspace() {
    if (!developVisible() || workspaceLoading) return;
    workspaceLoading = true;
    try {
      if (currentView === "home") {
        const [snapshot, all] = await Promise.all([api("/workspaces"), api("/threads")]);
        repositories = snapshot.repositories || [];
        renderRepositories();
        renderAttentionThreads(all.threads);
        renderThreadList(all.threads.filter((item) => !item.repository), $("development-loose-threads"), "loose");
      } else {
        const snapshot = await api("/workspaces");
        repositories = snapshot.repositories || [];
        renderRepositories();
        if (currentView === "repo") {
          renderCurrentRepository();
          await loadThreads(currentRepo, $("development-repo-threads"));
        }
      }
    } catch (error) { if (!isCancelled(error)) report(error.message); }
    finally { workspaceLoading = false; }
  }

  function renderCurrentRepository() {
    const root = repositories.find((item) => item.path === currentRepo);
    $("development-repo-title").textContent = root?.name || "開発ワークスペース";
    $("development-nav-repo").textContent = root?.name || "";
    if (!root) {
      $("development-repo-status").textContent = "登録先が見つかりません。";
      return;
    }
    const recent = root.latest_job;
    $("development-repo-status").textContent = [
      root.path, root.mode === "git" ? "ブランチ " + (root.branch || "不明") : "Git未設定",
      root.changed == null ? "変更 未確認" : "変更 " + root.changed + "件",
      recent ? "最後の依頼 " + statusLabel(recent.status, recent) + "（" + timestamp(recent.updated_at) + "）" : "開発依頼はまだありません",
      "確認 " + timestamp(root.observed_at),
    ].join(" · ");
    renderRepositoryExtras(root);
  }

  function renderRepositoryExtras(root) {
    const extras = root?.extra_folders || [];
    const count = $("development-repo-extra-count");
    if (count) count.textContent = extras.length ? extras.length + "件" : "なし";
    const list = $("development-repo-extra-list");
    if (!list) return;
    list.replaceChildren();
    if (!extras.length) {
      empty(list, "このリポジトリに紐付けた追加フォルダはありません。");
      return;
    }
    for (const extra of extras) {
      const row = append(list, "li", "");
      append(row, "span", extra.path + (extra.error ? " · " + extra.error : ""));
      button(row, "外す", async () => {
        await api("/config/root/extra", "DELETE", { repository: root.path, path: extra.path });
        report("追加フォルダの紐付けを外しました。");
        await refreshConfig();
        await refreshWorkspace();
      }, report);
    }
  }

  async function openRepository(path, trigger = null) {
    currentRepo = path;
    currentThread = null;
    newThreadId = undefined;
    if (trigger) {
      trigger.dataset.loading = "true";
      trigger.setAttribute("aria-busy", "true");
    }
    show("repo");
    renderCurrentRepository();
    const target = $("development-repo-threads");
    renderLoadingState(target, "開発チャットを読み込み中…");
    try {
      await loadThreads(path, target);
    } catch (error) {
      if (!isCancelled(error)) {
        target.replaceChildren();
        empty(target, "読み込みに失敗しました: " + (error.message || "通信エラー"));
        report(error.message);
      }
    } finally {
      if (trigger) {
        delete trigger.dataset.loading;
        trigger.removeAttribute("aria-busy");
      }
    }
  }

  function renderReplyBody(message, job) {
    if (job.summary) {
      if (window.PetitMarkdown?.renderTo) {
        window.PetitMarkdown.renderTo(message, job.summary);
      } else {
        message.textContent = job.summary;
      }
      return;
    }
    if (job.error) {
      message.classList.add("development-thread-error");
      message.textContent = "エラー: " + job.error;
      return;
    }
    message.textContent = states[job.status] || "";
  }

  // One tap continues a stopped job in the same thread; the CLI session resumes when the Core can.
  const stoppedGoal = "前回の作業が途中で止まりました。作業ファイルとGitの状態を確認し、前回の依頼の続きから進めてください。";
  const resumeGoals = {
    interrupted: stoppedGoal, failed: stoppedGoal, cancelled: stoppedGoal,
    checks_failed: "前回の変更で静的チェックが失敗しました。原因を確認して修正してください。",
  };

  function turnJobSignature(job) {
    return JSON.stringify([
      job.status, job.goal || "", Boolean(job.cancel_requested), job.summary || "", job.error || "", job.updated_at || "",
      job.pr?.state || "", job.pr?.number || "",
      (job.actions || []).map((a) => a.status),
    ]);
  }

  function buildTurnElement(job, latest = false) {
    const entry = document.createElement("article");
    entry.className = "development-thread-turn";
    entry.dataset.jobId = job.id;
    entry.dataset.jobStatus = job.status;
    entry.dataset.jobSig = turnJobSignature(job);
    const userEl = append(entry, "p", job.goal);
    userEl.className = "development-thread-user";
    const refreshThread = () => {
      if (currentView === "thread" && currentThread) return openThread(currentThread.thread_id);
    };
    if (job.status === "queued" && !job.cancel_requested) {
      const userActions = append(entry, "div", "");
      userActions.className = "development-thread-user-actions";
      const editBtn = append(userActions, "button", "依頼を編集");
      editBtn.type = "button";
      editBtn.className = "development-thread-edit-btn";
      editBtn.addEventListener("click", () => {
        if (entry.dataset.editingGoal === "true") return;
        entry.dataset.editingGoal = "true";
        userActions.hidden = true;
        const { form, textarea } = createGoalEditor(job, {
          onSaved: async () => {
            delete entry.dataset.editingGoal;
            await refreshThread();
          },
          onCancel: () => {
            delete entry.dataset.editingGoal;
            form.replaceWith(userEl);
            userActions.hidden = false;
          },
        });
        userEl.replaceWith(form);
        textarea.focus();
        textarea.setSelectionRange(textarea.value.length, textarea.value.length);
      });
    }
    const reply = append(entry, "div", "");
    reply.className = "development-thread-reply";
    const metaRow = append(reply, "div", "");
    metaRow.className = "development-thread-reply-meta";
    const metaLabel = append(metaRow, "strong", [job.provider || "CLI", statusLabel(job.status, job)].join(" · "));
    const onStatus = (status) => { metaLabel.textContent = [job.provider || "CLI", statusLabel(status, job)].join(" · "); };
    append(metaRow, "small", timestamp(job.updated_at)).className = "development-muted";
    const streamHost = append(reply, "div", "");
    streamHost.className = "development-thread-stream";
    const message = append(streamHost, "div", "");
    message.className = "message-body development-thread-body";
    const trace = createTrace(append(reply, "div", ""));
    if (active.has(job.status) && job.status !== "merging") {
      watchProgress(message, job, refreshThread, { replyBox: streamHost, trace, streamReply: true, onStatus });
    } else {
      renderReplyBody(message, job);
      const replyCopyText = job.summary ? String(job.summary) : (job.error ? "エラー: " + job.error : "");
      if (replyCopyText.trim() && window.PetitMarkdown?.createCopyButton) {
        const footer = document.createElement("div");
        footer.className = "message-footer development-reply-footer";
        const copyBtn = window.PetitMarkdown.createCopyButton(() => replyCopyText, {
          className: "development-reply-copy",
          ariaLabel: "開発チャットの回答をコピー",
        });
        if (copyBtn) {
          footer.append(copyBtn);
          streamHost.after(footer);
        }
      }
      const traces = (job.events || []).filter((ev) => ev.detail && ev.kind !== "cli_failure");
      if (traces.length) {
        const traceDetails = append(reply, "details", "");
        traceDetails.className = "development-thread-trace-details";
        append(traceDetails, "summary", "実行過程・途中応答（" + traces.length + "件）");
        createTrace(append(traceDetails, "div", "")).update(undefined, traces.map((ev) =>
          ev.kind === "cli_tool" ? ev.detail : (retryPhases[ev.kind] || phases[ev.kind] || ev.kind) + ": " + ev.detail), false);
      }
    }
    if (isMergedJob(job)) {
      const mergeReply = append(entry, "div", "");
      mergeReply.className = "development-thread-reply development-merge-reply";
      const mergeMeta = append(mergeReply, "div", "");
      mergeMeta.className = "development-thread-reply-meta";
      append(mergeMeta, "strong", "PETIT");
      const mergedBadge = append(mergeMeta, "span", "✓ マージ済み");
      mergedBadge.className = "development-merged-badge";
      append(mergeMeta, "small", timestamp(job.updated_at)).className = "development-muted";
      const mergeStream = append(mergeReply, "div", "");
      mergeStream.className = "development-thread-stream";
      const mergeBody = append(mergeStream, "div", "");
      mergeBody.className = "message-body development-thread-body";
      const prNum = job.pr?.number ? "PR #" + job.pr.number : "PR";
      append(mergeBody, "p", prNum + " をマージしました。");
      if (job.pr?.url) {
        const prLink = append(mergeBody, "a", prNum + " を開く");
        prLink.className = "development-pr-link";
        prLink.href = job.pr.url;
        prLink.target = "_blank";
        prLink.rel = "noopener noreferrer";
      }
    }
    if (job.status === "merging") {
      const panel = append(entry, "section", "");
      panel.className = "development-review development-merging";
      const bar = append(panel, "div", "");
      bar.className = "development-review-bar";
      const text = append(bar, "div", "");
      append(text, "strong", states.merging);
      const phaseEl = append(text, "span", "");
      phaseEl.className = "development-merge-phase";
      if (job.pr?.url) {
        const prLink = append(text, "a", "PR #" + (job.pr.number || "") + " を開く");
        prLink.className = "development-pr-link";
        prLink.href = job.pr.url;
        prLink.target = "_blank";
        prLink.rel = "noopener noreferrer";
      }
      watchProgress(phaseEl, job, refreshThread, { onStatus });
    }
    const review = job.status === "ready_for_review" || job.status === "merged_for_review";
    if (review) {
      // The decision stays visible: no need to open the details to finish a review.
      const panel = append(entry, "section", "");
      panel.className = "development-review";
      const bar = append(panel, "div", "");
      bar.className = "development-review-bar";
      const text = append(bar, "div", "");
      append(text, "strong", job.status === "merged_for_review" ? "マージ済み・レビュー待ち" : "レビュー待ち");
      const category = { decision: "要判断", report: "報告のみ", merged: "マージ済み" }[job.review_category];
      if (category) append(text, "span", category);
      if (job.review_stale) append(text, "span", "3日以上レビュー待ち");
      if (job.pre_review_summary) {
        append(text, "strong", job.pre_review_action === "close_ok" ? "推奨：閉じてOK" : "推奨：要判断");
        append(text, "p", job.pre_review_summary);
      }
      append(text, "span", job.status === "merged_for_review"
        ? "PRはマージ済みです。反映や動作確認が終わったらレビュー完了にしてください。"
        : job.merge_ready
          ? "PRが作成されています。CIを確認してマージするか、レビュー完了にしてください。"
          : "変更内容を確認して、問題なければ完了にしてください。");
      if (job.pr?.url) {
        const prLink = append(text, "a", "PR #" + (job.pr.number || "") + " を開く");
        prLink.className = "development-pr-link";
        prLink.href = job.pr.url;
        prLink.target = "_blank";
        prLink.rel = "noopener noreferrer";
      }
      const notice = document.createElement("p");
      notice.className = "development-review-notice";
      notice.setAttribute("role", "status");
      if (job.error) notice.textContent = job.error;
      const onError = (value) => { notice.textContent = value; };
      const actions = append(bar, "div", "");
      actions.className = "development-review-actions";
      if (job.merge_ready) {
        const mergeBtn = button(actions, "CI確認後マージ", async () => {
          await api("/jobs/" + encodeURIComponent(job.id) + "/merge", "POST");
          notifyIsland();
          await refreshThread();
        }, onError);
        mergeBtn.className = "development-primary";
      }
      const done = button(actions, "レビュー完了", async () => {
        await api("/jobs/" + encodeURIComponent(job.id) + "/complete", "POST");
        notifyIsland();
        await refreshThread();
      }, onError);
      if (!job.merge_ready) done.className = "development-primary";
      if (job.workspace) mountChanges(panel, job, onError, latest);
      panel.append(notice);
    }
    if (latest && resumeGoals[job.status] && currentThread) {
      const bar = append(entry, "div", "");
      bar.className = "development-review-bar development-resume";
      const text = append(bar, "div", "");
      append(text, "strong", statusLabel(job.status));
      append(text, "span", "同じ会話・同じモデル設定で続きを依頼します。");
      const notice = document.createElement("p");
      notice.className = "development-review-notice";
      notice.setAttribute("role", "status");
      const resumeId = crypto.randomUUID();
      button(bar, "続きから再開", async () => {
        const threadId = currentThread.thread_id;
        await api("/jobs/start", "POST", {
          request_id: resumeId, repository: currentThread.repository, goal: resumeGoals[job.status],
          thread_id: threadId, model_key: job.selection?.model_key || "auto",
          effort: job.selection?.effort || "medium",
        });
        justSubmittedThreadId = threadId;
        await refreshThread();
      }, (value) => { notice.textContent = value; }).className = "development-primary";
      entry.append(notice);
    }
    const detail = append(entry, "details", "");
    detail.className = "development-thread-details";
    if (job.status === "waiting_approval") {
      detail.dataset.attention = "true";
      detail.open = true;
    }
    append(detail, "summary", job.status === "waiting_approval" ? "PC操作の承認が必要です" : "詳細・進捗");
    const area = append(detail, "div", "");
    let cardMounted = false;
    const mountCard = () => {
      if (cardMounted) return;
      cardMounted = true;
      card(area, job, () => openThread(currentThread.thread_id), false, review);
    };
    if (detail.open) mountCard();
    detail.addEventListener("toggle", () => {
      if (detail.open) mountCard();
    });
    return entry;
  }

  function renderJobHistory(items) {
    const list = $("development-thread-history");
    if (!items.length) {
      list.replaceChildren();
      empty(list, "まだ開発依頼がありません。");
      return;
    }
    const threadId = currentThread?.thread_id || "";
    const showAll = !threadId || expandedHistoryThreads.has(threadId) || items.length <= INITIAL_VISIBLE_JOBS;
    const hiddenCount = showAll ? 0 : items.length - INITIAL_VISIBLE_JOBS;
    const visibleItems = showAll ? items : items.slice(-INITIAL_VISIBLE_JOBS);
    const existingTurns = Array.from(list.children).filter((el) => el.dataset?.jobId);
    const existingById = new Map(existingTurns.map((el) => [el.dataset.jobId, el]));
    const sameOrder =
      existingById.size === visibleItems.length &&
      visibleItems.every((job, idx) => existingTurns[idx]?.dataset?.jobId === job.id);

    const existingMore = list.querySelector(":scope > .development-history-more");
    if (sameOrder) {
      if (hiddenCount > 0) {
        if (existingMore) {
          existingMore.textContent = `過去の履歴を表示（残り ${hiddenCount}件）`;
        } else {
          const moreBtn = document.createElement("button");
          moreBtn.type = "button";
          moreBtn.className = "development-history-more";
          moreBtn.textContent = `過去の履歴を表示（残り ${hiddenCount}件）`;
          moreBtn.addEventListener("click", () => {
            if (threadId) expandedHistoryThreads.add(threadId);
            if (currentThread?.jobs) renderJobHistory(currentThread.jobs);
          });
          list.prepend(moreBtn);
        }
      } else if (existingMore) {
        existingMore.remove();
      }
      for (const job of visibleItems) {
        const currentEl = existingById.get(job.id);
        if (currentEl?.dataset.editingGoal === "true") {
          continue;
        }
        const nextSig = turnJobSignature(job);
        const isStreamingNow = active.has(job.status) && Boolean(currentEl?.querySelector("[data-progress-stream='true']"));
        const needsStream = active.has(job.status) && typeof EventSource === "function" && developVisible();
        if (isStreamingNow || (!needsStream && currentEl?.dataset.jobSig === nextSig)) {
          continue;
        }
        const replacement = buildTurnElement(job, job === items.at(-1));
        currentEl.replaceWith(replacement);
      }
    } else {
      const nodes = visibleItems.map((job) => buildTurnElement(job, job === items.at(-1)));
      if (hiddenCount > 0) {
        const moreBtn = document.createElement("button");
        moreBtn.type = "button";
        moreBtn.className = "development-history-more";
        moreBtn.textContent = `過去の履歴を表示（残り ${hiddenCount}件）`;
        moreBtn.addEventListener("click", () => {
          if (threadId) expandedHistoryThreads.add(threadId);
          if (currentThread?.jobs) renderJobHistory(currentThread.jobs);
        });
        nodes.unshift(moreBtn);
      }
      list.replaceChildren(...nodes);
    }

    if (justSubmittedThreadId && justSubmittedThreadId === currentThread?.thread_id) {
      justSubmittedThreadId = null;
      const lastTurn = list.lastElementChild;
      if (lastTurn && window.PetitChatMotion) {
        const userEl = lastTurn.querySelector(".development-thread-user");
        const replyEl = lastTurn.querySelector(".development-thread-reply");
        if (userEl) window.PetitChatMotion.animateMessageIn(userEl, true);
        if (replyEl) window.PetitChatMotion.animateMessageIn(replyEl, false);
      }
      lastTurn?.scrollIntoView?.({ behavior: "smooth", block: "end" });
    }
  }

  async function openThread(id, hint = null) {
    if (!developVisible()) return;
    const reqSeq = ++threadRequestSeq;
    openingThread = true;
    const prevView = currentView;
    const threadChanged = currentThread?.thread_id !== id;
    const wasJustSubmitted = justSubmittedThreadId === id;
    const trigger = hint?.control || null;
    if (trigger) {
      trigger.dataset.loading = "true";
      trigger.setAttribute("aria-busy", "true");
    }
    if (threadChanged && !wasJustSubmitted) {
      const hintRepo = hint?.repository ?? currentRepo;
      currentThread = null;
      newThreadId = undefined;
      currentRepo = hintRepo;
      show("thread");
      $("development-thread-rename-form").hidden = true;
      $("development-thread-title").textContent = hint?.title || "読み込み中…";
      $("development-nav-thread").textContent = hint?.title || "読み込み中…";
      const hintParent = repositories.find((item) => item.path === hintRepo);
      $("development-back-thread").textContent = "← " + (hintParent?.name || (hintRepo ? "リポジトリ" : "一覧"));
      $("development-thread-meta").textContent = "スレッドを読み込み中…";
      $("development-thread-attach").hidden = true;
      renderLoadingState($("development-thread-history"), "開発チャットを読み込み中…");
      scrollViewToDefaultPosition("thread");
    }
    try {
      const data = await api("/threads/" + encodeURIComponent(id));
      if (reqSeq !== threadRequestSeq) return;
      currentThread = data;
      currentRepo = data.repository;
      if (currentView !== "thread") show("thread");
      if (threadChanged) $("development-thread-rename-form").hidden = true;
      $("development-thread-title").textContent = data.title || "開発チャット";
      $("development-nav-thread").textContent = data.title || "開発チャット";
      const parent = repositories.find((item) => item.path === data.repository);
      $("development-back-thread").textContent = "← " + (parent?.name || (data.repository ? "リポジトリ" : "一覧"));
      const waiting = data.jobs.filter((job) => noticed.has(job.status)).map((job) => job.id);
      if (waiting.length && !panel.hidden) window.PetitIslandStatus?.acknowledgeReviews?.(waiting);
      const latest = data.jobs[data.jobs.length - 1];
      syncThreadComposerDefaults(data, threadChanged);
      $("development-thread-meta").textContent = [
        data.repository || "リポジトリなし", latest?.provider || "CLI未選択",
        latest ? statusLabel(latest.status, latest) : "未開始",
      ].join(" · ");
      renderJobHistory(data.jobs);
      const attachPanel = $("development-thread-attach");
      attachPanel.hidden = Boolean(data.repository) || !repositories.some((item) => !item.error);
      const select = $("development-thread-attach-repo");
      select.replaceChildren();
      for (const root of repositories.filter((item) => !item.error)) {
        const option = new Option(root.name + (root.mode === "git" ? "（Git）" : "（フォルダ）"), root.path);
        option.title = root.path;
        select.add(option);
      }
      if ((prevView !== "thread" || threadChanged) && !wasJustSubmitted) {
        scrollViewToDefaultPosition("thread");
      }
    } catch (error) {
      if (!isCancelled(error) && reqSeq === threadRequestSeq) {
        if (threadChanged && !wasJustSubmitted) {
          $("development-thread-meta").textContent = "読み込みに失敗しました";
          const history = $("development-thread-history");
          history.replaceChildren();
          empty(history, "読み込みに失敗しました: " + (error.message || "通信エラー"));
        }
        report(error.message);
      }
    } finally {
      if (trigger) {
        delete trigger.dataset.loading;
        trigger.removeAttribute("aria-busy");
      }
      if (reqSeq === threadRequestSeq) openingThread = false;
    }
  }

  async function checkThreadRevision({ resume = false } = {}) {
    if (!developVisible() || currentView !== "thread" || !currentThread || openingThread || checkingThreadRevision) return;
    const { thread_id: id, revision } = currentThread;
    const requestSeq = threadRequestSeq;
    checkingThreadRevision = true;
    try {
      const state = await api("/threads/" + encodeURIComponent(id) + "/revision");
      if (!developVisible() || currentView !== "thread" || requestSeq !== threadRequestSeq) return;
      if (state.revision !== revision) await openThread(id);
      else if (resume) renderJobHistory(currentThread.jobs);
    } catch (error) {
      if (!isCancelled(error) && requestSeq === threadRequestSeq) report(error.message);
    } finally {
      checkingThreadRevision = false;
    }
  }

  async function refreshJobs() {
    if (!developVisible() || !legacy.open || !advanced.open || updatingJobs) return;
    updatingJobs = true;
    try {
      const result = await api("/jobs");
      for (const [id, element] of mounted) {
        if (!result.jobs.some((job) => job.id === id)) {
          element.remove(); mounted.delete(id);
        }
      }
      if (!result.jobs.length) {
        jobs.textContent = "過去の開発ジョブはありません。";
        return;
      }
      if (!mounted.size) jobs.replaceChildren();
      for (const job of [...result.jobs].reverse()) {
        const signature = JSON.stringify(job);
        let box = mounted.get(job.id);
        if (!box) {
          box = document.createElement("article");
          mounted.set(job.id, box);
          jobs.prepend(box);
        }
        if (box.dataset.editingGoal === "true") continue;
        const needsStream = active.has(job.status) && typeof EventSource === "function" && !box.querySelector("[data-progress-stream]");
        if (signature !== box.jobSignature || needsStream) {
          box.jobSignature = signature;
          card(box, job, refreshJobs);
        }
      }
    } catch (error) { if (!isCancelled(error)) report(error.message); }
    finally { updatingJobs = false; }
  }

  function formatUsd(amount) {
    const value = Number(amount || 0);
    if (!Number.isFinite(value) || value <= 0) return "$0.00";
    return value < 0.01 ? "$" + value.toFixed(4) : "$" + value.toFixed(2);
  }

  function providerUsageSummary(item) {
    if (item.key === "deepseek") {
      if (!item.configured) return { status: "off", text: "未設定" };
      const costText = "今日 " + formatUsd(item.today_cost_usd);
      if (!item.permitted) return { status: "off", text: costText + " · 無効" };
      return { status: "ok", text: costText };
    }
    if (!item.configured) return { status: "off", text: "未設定" };
    if (!item.permitted) return { status: "off", text: "無効" };
    if (item.authenticated === false) return { status: "unknown", text: "未認証" };
    if (item.five_hour == null && item.weekly == null) return { status: "unknown", text: "確認待ち" };
    if (item.key === "claude_code") {
      const snapshot = item.quota_snapshot;
      const formatTime = (seconds) => new Date(seconds * 1000).toLocaleString("ja-JP", {
        month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
      });
      const errorLabel = (code) => ({
        rate_limited: "レート制限(429)",
        auth_expired: "認証期限切れ(401)",
        no_token: "認証情報なし",
        network_error: "通信エラー",
        server_error: "サーバーエラー",
        invalid_response: "応答形式エラー",
      }[code] || code || "取得エラー");
      if (item.estimated) {
        const text = "推定 " + quotaText({ five_hour: item.five_hour, weekly: item.weekly });
        const status = item.five_hour === 0 || item.weekly === 0 ? "limit" : "unknown";
        const details = [];
        if (snapshot?.state === "error") {
          const at = snapshot.last_attempt_at ? " · " + formatTime(snapshot.last_attempt_at) : "";
          details.push("実測取得失敗（" + errorLabel(snapshot.error) + "）" + at);
        } else if (snapshot?.state === "expired") {
          details.push("実測期限切れ");
        } else {
          details.push("実測未取得（PETIT内推定を表示）");
        }
        if (snapshot?.last_snapshot?.updated_at) {
          const prev = snapshot.last_snapshot;
          details.push("前回実測 " + formatTime(prev.updated_at) + "（5時間 " +
            (prev.five_hour == null ? "-" : prev.five_hour + "%") + " / 週次 " +
            (prev.weekly == null ? "-" : prev.weekly + "%") + "）");
        }
        if (snapshot?.limited) details.push("利用制限を検知");
        return { status, text, details };
      }
      const text = "残量 " + quotaText(snapshot || item);
      const isFresh = snapshot && snapshot.updated_at && !snapshot.stale && (Date.now() / 1000 - snapshot.updated_at < 300);
      const status = item.five_hour === 0 || item.weekly === 0 ? "limit" :
        (item.available && isFresh ? "ok" : "unknown");
      if (!snapshot || !snapshot.updated_at) return { status, text };
      const source = snapshot.source === "statusline" ? "Claude Code" : "Claude OAuth";
      const freshness = snapshot.stale ? "（やや古い）" : "";
      const details = [source + " · " + formatTime(snapshot.updated_at) + " 取得" + freshness];
      if (snapshot.five_hour_resets_at) details.push("5時間 更新 " + formatTime(snapshot.five_hour_resets_at));
      if (snapshot.weekly_resets_at) details.push("週次 更新 " + formatTime(snapshot.weekly_resets_at));
      if (snapshot.model_limits && typeof snapshot.model_limits === "object") {
        const modelParts = Object.entries(snapshot.model_limits)
          .filter(([, win]) => win && win.remaining_percent != null)
          .map(([name, win]) => name + " " + win.remaining_percent + "%");
        if (modelParts.length) details.push("モデル別 週次 " + modelParts.join(" / "));
      }
      if (snapshot.limited) details.push("取得後に利用制限を検知");
      return { status, text, details };
    }
    const pct = (value) => (value == null ? "-" : value + "%");
    const text = "5h " + pct(item.five_hour) + " · 週 " + pct(item.weekly) + (item.estimated ? " 推定" : "");
    if (item.five_hour === 0 || item.weekly === 0) return { status: "limit", text };
    return { status: item.available ? "ok" : "unknown", text };
  }

  function renderProviderUsage(providers) {
    const host = $("development-provider-usage");
    if (!host) return;
    if (!Array.isArray(providers) || !providers.length) {
      host.replaceChildren();
      return;
    }
    const chips = providers.map((item) => {
      const summary = providerUsageSummary(item);
      const chip = document.createElement("div");
      chip.className = "development-usage-chip";
      chip.dataset.provider = item.key || "";
      chip.dataset.status = summary.status;
      const head = document.createElement("div");
      head.className = "development-usage-chip-head";
      const dot = document.createElement("span");
      dot.className = "development-usage-dot";
      dot.setAttribute("aria-hidden", "true");
      const label = document.createElement("span");
      label.textContent = item.label || item.key || "";
      head.append(dot, label);
      const value = document.createElement("div");
      value.className = "development-usage-chip-value";
      value.textContent = summary.text;
      chip.append(head, value);
      if (item.key === "claude_code") value.classList.add("development-usage-chip-detail");
      for (const detail of summary.details || []) {
        append(chip, "div", detail).className = "development-usage-chip-value development-usage-chip-detail";
      }
      return chip;
    });
    host.replaceChildren(...chips);
  }

  async function refreshUsage(force = false) {
    if (!developVisible() || updatingUsage || (!force && Date.now() - lastUsage < 60000)) return;
    updatingUsage = true;
    try {
      const response = await api("/usage");
      renderProviderUsage(response.providers);
      $("development-usage").textContent = Object.values(response.models || {}).map((item) =>
        item.label + " " + quotaText(item) + (item.available ? "" : " · 利用可否を確認")).join(" ｜ ");
      lastUsage = Date.now();
    } catch (error) { if (!isCancelled(error)) report(error.message); }
    finally { updatingUsage = false; }
  }

  function renderConfig(data) {
    const selected = form.elements.repository.value;
    const select = form.elements.repository;
    select.replaceChildren(new Option("指定なし（PC内の全ファイルを見る）", ""));
    for (const root of data.repositories.filter((item) => !item.error)) {
      select.add(new Option(root.name + (root.mode === "git" ? "（Git）" : "（フォルダ）"), root.path));
    }
    select.value = currentView === "home" ? selected : currentRepo;
    const model = form.elements.model_key;
    const modelValue = model.value;
    const latestJob = currentView === "thread" ? (currentThread?.jobs || []).slice(-1)[0] || null : null;
    model.replaceChildren(new Option(autoOptionLabel(latestJob), "auto"),
      ...data.models.map((item) => new Option(item.label, item.key)));
    model.value = modelValue || "auto";
    const list = $("development-root-list");
    list.replaceChildren();
    for (const root of data.repositories) {
      const row = append(list, "li", root.path + (root.error ? " · " + root.error : ""));
      if (root.source === "environment") append(row, "small", " サーバー設定");
      else button(row, "登録を外す", async () => {
        await api("/config/root", "DELETE", { path: root.path });
        await refreshConfig();
        await refreshWorkspace();
      }, report);
      if ((root.extra_folders || []).length) {
        const sub = append(row, "ul", "");
        sub.className = "development-extra-sublist";
        for (const extra of root.extra_folders) {
          const extraRow = append(sub, "li", extra.path + (extra.error ? " · " + extra.error : ""));
          button(extraRow, "外す", async () => {
            await api("/config/root/extra", "DELETE", { repository: root.path, path: extra.path });
            await refreshConfig();
            await refreshWorkspace();
          }, report);
        }
      }
    }
  }

  async function refreshConfig() {
    if (!developVisible()) return;
    try { renderConfig(await api("/config")); }
    catch (error) { if (!isCancelled(error)) report(error.message); }
  }

  if (form.elements.goal) {
    let composing = false;
    let composeTimer = null;
    const isCoarsePointer = () =>
      typeof window.matchMedia === "function" && window.matchMedia("(pointer: coarse)").matches;
    form.elements.goal.addEventListener("compositionstart", () => {
      composing = true;
      if (composeTimer) clearTimeout(composeTimer);
    });
    form.elements.goal.addEventListener("compositionend", () => {
      composing = true;
      if (composeTimer) clearTimeout(composeTimer);
      composeTimer = setTimeout(() => {
        composing = false;
      }, 50);
    });
    form.elements.goal.addEventListener("keydown", (event) => {
      // On touch/mobile devices (coarse pointer), Enter should insert a newline instead of submitting.
      if (isCoarsePointer()) return;
      if (event.key !== "Enter" || event.shiftKey) return;
      if (composing || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      if (event.repeat || form.querySelector('[type="submit"]')?.disabled || devPromptBox?.isBusy?.()) return;
      form.requestSubmit();
    });
  }

  form.elements.model_key?.addEventListener("change", () => { modelSelectionTouched = true; });
  form.elements.effort?.addEventListener("change", () => { modelSelectionTouched = true; });
  form.addEventListener("input", () => { requestId = undefined; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = form.querySelector('[type="submit"]');
    if (submit.disabled) return;
    submit.disabled = true;
    devPromptBox?.setStatus("think", "開発ジョブを送信中…");
    const input = Object.fromEntries(new FormData(form));
    input.repository = currentView === "home" ? input.repository : currentRepo;
    requestId ||= crypto.randomUUID();
    try {
      if (!currentThread) {
        newThreadId ||= crypto.randomUUID().replace(/-/g, "");
        currentThread = await api("/threads", "POST", {
          thread_id: newThreadId, repository: input.repository, title: "",
        });
      }
      const job = await api("/jobs/start", "POST", {
        ...input, thread_id: currentThread.thread_id, request_id: requestId,
        lightweight: input.lightweight === "on",
      });
      requestId = undefined;
      newThreadId = undefined;
      modelSelectionTouched = false;
      if (form.elements.goal.value === input.goal) {
        form.elements.goal.value = "";
        devPromptBox?.fit();
      }
      justSubmittedThreadId = currentThread.thread_id;
      const submittedThreadId = currentThread.thread_id;
      devPromptBox?.setStatus("done", "開発ジョブを開始しました", 2.0);
      report("開発を受け付けました: " + statusLabel(job.status));
      await openThread(submittedThreadId);
      void refreshWorkspace();
      if (!currentThread?.title) {
        setTimeout(() => {
          if (currentThread?.thread_id === submittedThreadId && !currentThread.title) {
            void openThread(submittedThreadId);
            void refreshWorkspace();
          }
        }, 1800);
      }
    } catch (error) {
      devPromptBox?.setStatus("error", error.message || "送信に失敗しました", 3.0);
      report(error.message);
    }
    finally { submit.disabled = false; }
  });

  folders.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await api("/config/root", "POST", { path: folders.elements.path.value.trim() });
      folders.reset();
      report("フォルダを登録しました。");
      await refreshConfig();
      await refreshWorkspace();
    } catch (error) { report(error.message); }
  });
  const extraForm = $("development-repo-extra-form");
  if (extraForm) {
    extraForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!currentRepo) return;
      try {
        await api("/config/root/extra", "POST", {
          repository: currentRepo,
          path: extraForm.elements.path.value.trim(),
        });
        extraForm.reset();
        report("追加フォルダを紐付けました。");
        await refreshConfig();
        await refreshWorkspace();
      } catch (error) { report(error.message); }
    });
  }
  const goHome = () => {
    currentRepo = ""; currentThread = null; newThreadId = undefined;
    show("home"); void refreshWorkspace();
  };
  $("development-back-home").addEventListener("click", goHome);
  $("development-nav-home").addEventListener("click", goHome);
  $("development-back-thread").addEventListener("click", () => {
    const repo = currentThread?.repository || "";
    currentThread = null; newThreadId = undefined;
    if (repo) void openRepository(repo);
    else { currentRepo = ""; show("home"); void refreshWorkspace(); }
  });
  $("development-thread-rename").addEventListener("click", () => {
    if (!currentThread) return;
    const form = $("development-thread-rename-form");
    form.hidden = !form.hidden;
    if (!form.hidden) {
      const input = $("development-thread-rename-input");
      input.value = currentThread.title || "";
      input.focus();
    }
  });
  $("development-thread-rename-cancel").addEventListener("click", () => {
    $("development-thread-rename-form").hidden = true;
  });
  $("development-thread-rename-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!currentThread) return;
    const input = $("development-thread-rename-input");
    try {
      const response = await fetch("/api/threads/" + encodeURIComponent(currentThread.thread_id), {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: input.value }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || "タイトルを更新できませんでした。");
      currentThread.title = data.title;
      $("development-thread-title").textContent = data.title || "開発チャット";
      $("development-nav-thread").textContent = data.title || "開発チャット";
      $("development-thread-rename-form").hidden = true;
      void refreshWorkspace();
    } catch (error) { report(error.message); }
  });
  $("development-thread-attach-button").addEventListener("click", async () => {
    if (!currentThread) return;
    try {
      const root = $("development-thread-attach-repo").value;
      const result = await api("/threads/" + encodeURIComponent(currentThread.thread_id) +
        "/repository", "POST", { repository: root });
      currentThread.repository = result.repository;
      currentRepo = result.repository;
      await openThread(currentThread.thread_id);
      void refreshWorkspace();
    } catch (error) { report(error.message); }
  });
  async function openJobThread(jobId) {
    try {
      const all = await api("/threads");
      const threads = all.threads || [];
      const exact = jobId ? threads.find((item) => item.latest_job?.id === jobId) : null;
      const fallback = exact
        || threads.find((item) => item.latest_job?.status === "running")
        || threads.find((item) => Object.hasOwn(attentionPriority, item.latest_job?.status));
      if (fallback) await openThread(fallback.thread_id);
    } catch (error) { if (!isCancelled(error)) report(error.message); }
  }
  window.PetitDevelopment = { attachProposal, openThread, openJobThread };

  // A notification links to its thread with ?dev_thread=<id>; open it once and drop the parameter.
  const openLinkedThread = () => {
    const url = new URL(window.location.href);
    const id = url.searchParams.get("dev_thread");
    if (!id) return;
    url.searchParams.delete("dev_thread");
    window.history.replaceState(window.history.state, "", url);
    void openThread(id);
  };
  const refresh = (forceUsage = false) => {
    void refreshConfig();
    void refreshWorkspace();
    void refreshJobs();
    void refreshUsage(forceUsage);
    if (forceUsage && currentView === "thread" && currentThread) void openThread(currentThread.thread_id);
    else void checkThreadRevision({ resume: true });
  };
  $("development-refresh").addEventListener("click", () => refresh(true));
  advanced.addEventListener("toggle", () => {
    if (advanced.open) { void refreshJobs(); void refreshUsage(); }
    else closeStreamsIn(legacy);
  });
  legacy.addEventListener("toggle", () => {
    if (legacy.open) void refreshJobs();
    else closeStreamsIn(legacy);
  });
  window.addEventListener("petit:area-change", (event) => {
    if (event.detail?.area === "development") {
      const hasLinkedThread = new URL(window.location.href).searchParams.has("dev_thread");
      animateViewEnter(levels[currentView], "fade");
      refresh();
      openLinkedThread();
      if (!hasLinkedThread) scrollViewToDefaultPosition(currentView);
    } else {
      closeStreamsIn(panel);
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (developVisible()) refresh();
  });
  setInterval(() => {
    if (!developVisible()) return;
    if (currentView === "thread") void checkThreadRevision({ resume: true });
    else void refreshWorkspace();
    void refreshJobs();
    void refreshUsage();
  }, 30000);
  show("home");
  if (!panel.hidden) { refresh(); openLinkedThread(); }
})();
