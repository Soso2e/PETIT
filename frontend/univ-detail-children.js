// PETIT Univ detail: append the selected parent task's child tasks to the existing detail panel.
(() => {
  if (window.PetitUnivDetailChildren?.initialized) return;

  const panel = () => document.querySelector("#detail-panel");
  const taskIdOf = (task, index = 0) => String(task?.id || task?.external_id || task?.url || `task-${index}`);
  const normalize = (value) => String(value ?? "").trim();

  const childTasksOf = (parent, tasks) => {
    if (!parent) return [];
    const parentId = normalize(parent.id);
    const parentExternalId = normalize(parent.external_id);
    const parentKey = taskIdOf(parent, tasks.indexOf(parent));
    return tasks.filter((task, index) => {
      if (taskIdOf(task, index) === parentKey) return false;
      const directIdMatch = parentId && normalize(task.parent_task_id) === parentId;
      const externalMatch = parentExternalId && normalize(task.parent_external_id) === parentExternalId;
      const rootMatch = normalize(task.root_task_id) === parentKey && normalize(task.hierarchy_role) === "child";
      return directIdMatch || externalMatch || rootMatch;
    });
  };

  const priorityLabel = (task) => {
    const value = normalize(task.priority).toLowerCase();
    if (value === "high") return "高";
    if (["mid", "medium"].includes(value)) return "通常";
    if (value === "low") return "低";
    return "未設定";
  };

  const focusChild = (task, index) => {
    const id = taskIdOf(task, index);
    const target = document.querySelector(`#constellation-grid [data-task-id="${CSS.escape(id)}"]`);
    if (target instanceof HTMLElement) {
      target.click();
      return;
    }
    window.PetitUnivSpace?.focusTask?.(id);
  };

  const buildSection = (children, tasks) => {
    const section = document.createElement("section");
    section.className = "detail-children";
    section.dataset.univDetailChildren = "true";

    const heading = document.createElement("div");
    heading.className = "detail-children__heading";
    const label = document.createElement("span");
    label.textContent = "子タスク";
    const count = document.createElement("strong");
    count.textContent = `${children.length}件`;
    heading.append(label, count);
    section.appendChild(heading);

    const list = document.createElement("div");
    list.className = "detail-children__list";
    children.forEach((task) => {
      const index = tasks.indexOf(task);
      const button = document.createElement("button");
      button.type = "button";
      button.className = "detail-children__item";
      button.dataset.taskId = taskIdOf(task, index);

      const title = document.createElement("span");
      title.textContent = normalize(task.title) || "名称未設定";
      const meta = document.createElement("small");
      meta.textContent = `${priorityLabel(task)} · ${normalize(task.due_date) || "期限なし"}`;
      button.append(title, meta);
      button.addEventListener("click", () => focusChild(task, index));
      list.appendChild(button);
    });
    section.appendChild(list);
    return section;
  };

  const ensureStyles = () => {
    if (document.querySelector("style[data-univ-detail-children-style]")) return;
    const style = document.createElement("style");
    style.dataset.univDetailChildrenStyle = "true";
    style.textContent = `
      .detail-children { margin-top: 18px; padding-top: 16px; border-top: 1px solid rgba(157,180,255,.16); }
      .detail-children__heading { display:flex; align-items:center; justify-content:space-between; gap:12px; margin-bottom:10px; }
      .detail-children__heading span { color:rgba(205,217,255,.58); font:500 9px/1 "DM Mono",monospace; letter-spacing:.14em; }
      .detail-children__heading strong { color:rgba(235,240,255,.78); font-size:11px; }
      .detail-children__list { display:grid; gap:8px; }
      .detail-children__item { width:100%; display:grid; gap:3px; padding:10px 12px; border:1px solid rgba(157,180,255,.15); border-radius:13px; color:inherit; text-align:left; background:rgba(12,18,42,.62); cursor:pointer; }
      .detail-children__item:hover,.detail-children__item:focus-visible { outline:none; border-color:rgba(188,205,255,.5); background:rgba(24,34,72,.82); }
      .detail-children__item span { overflow:hidden; font-size:12px; font-weight:700; text-overflow:ellipsis; white-space:nowrap; }
      .detail-children__item small { color:rgba(205,217,255,.55); font-size:9px; }
    `;
    document.head.appendChild(style);
  };

  const render = () => {
    const detailPanel = panel();
    const selectedId = normalize(detailPanel?.dataset.taskId);
    const content = detailPanel?.querySelector(".detail-panel__content");
    if (!selectedId || !content) return;

    const tasks = window.PetitUniverse?.tasks?.() || [];
    const parent = tasks.find((task, index) => taskIdOf(task, index) === selectedId);
    const children = childTasksOf(parent, tasks);
    const existing = content.querySelector('[data-univ-detail-children="true"]');
    if (!children.length) {
      existing?.remove();
      return;
    }
    ensureStyles();
    const next = buildSection(children, tasks);
    if (existing) existing.replaceWith(next);
    else content.appendChild(next);
  };

  const initialize = () => {
    const detailPanel = panel();
    if (!detailPanel) return;
    const observer = new MutationObserver((records) => {
      const meaningful = records.some((record) => Array.from(record.addedNodes).some((node) => (
        node instanceof Element && !node.matches('[data-univ-detail-children="true"]')
      )));
      if (meaningful) render();
    });
    observer.observe(detailPanel, { childList: true });
    document.addEventListener("click", (event) => {
      const target = event.target instanceof Element
        ? event.target.closest("#constellation-grid [data-task-id]")
        : null;
      if (target) window.requestAnimationFrame(render);
    });
    document.addEventListener("petit:tasks-updated", () => queueMicrotask(render));
    render();
  };

  window.PetitUnivDetailChildren = { initialized: true, refresh: render };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initialize, { once: true });
  else initialize();
})();
