/*
 * プティちゃん Web版: ブラウザ内を歩き回るマスコット＋設定カード。
 *
 * - 共通描画は petit-mascot.js。ここは「どこを歩くか」「いつ何をするか」だけを持つ。
 * - 操作を妨げない: レイヤー全体は pointer-events:none。マスコット本体(小さな領域)だけが反応し、
 *   ボタンや入力欄の上には立ち止まらない。チャット欄があればその上を床にする。
 * - 負荷: rAF は歩行・落下の間だけ。待機中は setTimeout とCSSアニメのみ。タブ非表示で停止。
 * - 状態: document の 'petit:mascot' イベント（PetitMascot.signal）で表情と動作を切り替える。
 */
(() => {
  'use strict';
  const M = window.PetitMascot;
  if (!M || window.PetitMascotWeb) return;

  const KEY = 'petit_mascot_web_v1';
  const SLEEP_AFTER_MS = 3 * 60 * 1000;
  const FOOT = 0.9; // SVG高さに対する足元の位置
  const INTERACTIVE = 'a,button,input,textarea,select,label,summary,iframe,canvas,[role="button"],[role="link"],[role="tab"],[contenteditable=""],[contenteditable="true"]';
  const isChatInput = (el) => el?.id === 'input' || el?.id === 'chat-input';
  const mobile = () => window.matchMedia('(max-width: 760px)').matches;

  // ------------------------------------------------------------ preferences
  const defaults = () => ({
    enabled: !mobile() && !window.petitWorkspace, roam: true, size: mobile() ? 56 : 72,
    preset: 'pear', body: '', ring: '', motion: 'auto',
  });
  function normalize(raw) {
    const d = defaults();
    const size = Math.round(Number(raw.size));
    return {
      enabled: typeof raw.enabled === 'boolean' ? raw.enabled : d.enabled,
      roam: raw.roam !== false,
      size: Number.isFinite(size) ? Math.min(160, Math.max(40, size)) : d.size,
      preset: Object.hasOwn(M.PRESETS, raw.preset) ? raw.preset : 'pear',
      body: M.isHex(raw.body) ? raw.body : '',
      ring: M.isHex(raw.ring) ? raw.ring : '',
      motion: M.MOTION_MODES.includes(raw.motion) ? raw.motion : 'auto',
    };
  }
  function load() {
    try { return normalize({ ...defaults(), ...JSON.parse(localStorage.getItem(KEY) || '{}') }); }
    catch { return defaults(); }
  }
  let prefs = load();
  function setPrefs(next) {
    prefs = normalize({ ...prefs, ...next });
    try { localStorage.setItem(KEY, JSON.stringify(prefs)); } catch { /* 表示設定のみ */ }
    applyPrefs();
    syncSettingsCard();
    window.dispatchEvent(new CustomEvent('petit:mascot-prefs', { detail: { ...prefs } }));
  }
  const colorOptions = () => ({ preset: prefs.preset, body: prefs.body || undefined, ring: prefs.ring || undefined });

  // ------------------------------------------------------------ walker state
  let layer = null, holder = null, bubble = null, mascot = null;
  const st = {
    x: 0, y: 0, targetX: null, facing: 1, mode: 'idle', run: false, vx: 0, vy: 0,
    petit: 'idle', lastInput: Date.now(), clicks: [], raf: 0, last: 0, timer: 0, bubbleTimer: 0,
    pointer: null, lookQueued: false, drag: null, relayoutTimer: 0, stopLife: null,
    ring: { x: 0, y: 0, vx: 0, vy: 0, px: null, py: null },
  };
  const size = () => prefs.size;
  const canMove = () => mascot && mascot.motionAllowed();

  function floor() {
    const s = size();
    const form = document.getElementById('chat-form');
    if (form && form.getClientRects().length) {
      const r = form.getBoundingClientRect();
      const controls = form.previousElementSibling?.classList?.contains('petit-thread-controls')
        ? form.previousElementSibling.getBoundingClientRect() : null;
      const top = controls && controls.height ? Math.min(r.top, controls.top) : r.top;
      if (r.width > s * 2.5 && top > s * 1.6 && top < window.innerHeight)
        return { y: top - 2, min: r.left + 4, max: r.right - s - 4 };
    }
    const nav = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--petit-bottom-nav-height')) || 0;
    return { y: window.innerHeight - Math.max(6, mobile() ? nav : 0), min: 8, max: Math.max(8, window.innerWidth - s - 8) };
  }
  const topFor = (f) => f.y - size() * FOOT;
  const clampX = (x, f = floor()) => Math.min(f.max, Math.max(f.min, x));

  function place() {
    holder.style.transform = `translate3d(${Math.round(st.x)}px, ${Math.round(st.y)}px, 0)`;
    if (bubble?.classList.contains('pmw-show')) alignBubble();
  }

  // ボタン・入力欄・リンク・3D表示などの上には立たない。
  function spotFree(x, y) {
    const s = size();
    for (const [fx, fy] of [[0.5, 0.4], [0.28, 0.72], [0.72, 0.72], [0.5, 0.86]]) {
      const px = x + s * fx, py = y + s * fy;
      if (px < 0 || py < 0 || px > window.innerWidth || py > window.innerHeight) continue;
      const hit = document.elementsFromPoint(px, py).find((node) => !layer.contains(node));
      if (hit && hit.closest(INTERACTIVE)) return false;
    }
    return true;
  }
  function pickTarget() {
    const f = floor(), y = topFor(f);
    if (f.max - f.min < size()) return null;
    for (let i = 0; i < 8; i++) {
      const x = f.min + Math.random() * (f.max - f.min);
      if (Math.abs(x - st.x) < size() * 0.8) continue;
      if (spotFree(x, y)) return x;
    }
    return null;
  }

  // ------------------------------------------------------------ motion (rAF only while moving)
  const softClamp = (v, max) => max * Math.tanh(v / max);
  function resetRingPhysics() {
    st.ring = { x: 0, y: 0, vx: 0, vy: 0, px: st.x, py: st.y };
    mascot?.setRingOffset(null);
  }
  function stepRing(dt) {
    if (!mascot || !canMove() || document.documentElement.dataset.petitPerformance === 'lite') {
      if (st.ring.x || st.ring.y || st.ring.vx || st.ring.vy) resetRingPhysics();
      else { st.ring.px = st.x; st.ring.py = st.y; }
      return false;
    }
    if (st.ring.px == null) { st.ring.px = st.x; st.ring.py = st.y; }
    const dx = st.x - st.ring.px, dy = st.y - st.ring.py;
    st.ring.px = st.x; st.ring.py = st.y;
    st.ring.x -= dx; st.ring.y -= dy;
    if (
      st.mode === 'idle' && dx === 0 && dy === 0 &&
      Math.abs(st.ring.x) < 0.25 && Math.abs(st.ring.y) < 0.25 &&
      Math.abs(st.ring.vx) < 2 && Math.abs(st.ring.vy) < 2
    ) {
      resetRingPhysics();
      return false;
    }
    const steps = Math.max(1, Math.min(4, Math.ceil(dt / 0.016)));
    const h = dt / steps;
    for (let i = 0; i < steps; i++) {
      // 横は少し遅れて追従、縦は柔らかく上下に大きく外れるばね定数にする。
      const ax = -170 * st.ring.x - 16 * st.ring.vx;
      const ay = -70 * st.ring.y - 7 * st.ring.vy;
      st.ring.vx += ax * h;
      st.ring.vy += ay * h;
      st.ring.x += st.ring.vx * h;
      st.ring.y += st.ring.vy * h;
    }
    const svgScale = 512 / size();
    // 高い所からの落下でも着地時に張り付かずすぐバウンドできるよう物理変位を緩く抑える。
    const maxPhysY = 135 / svgScale;
    if (st.ring.y < -maxPhysY) { st.ring.y = -maxPhysY; if (st.ring.vy < 0) st.ring.vy *= 0.5; }
    else if (st.ring.y > maxPhysY) { st.ring.y = maxPhysY; if (st.ring.vy > 0) st.ring.vy *= 0.5; }
    const svgX = softClamp(st.ring.x * svgScale * st.facing, 52);
    const svgY = softClamp(st.ring.y * svgScale, 110);
    const rot = softClamp(svgX * 0.22, 14);
    mascot.setRingOffset(svgX, svgY, rot);
    return true;
  }
  function startLoop() {
    if (st.raf) return;
    st.last = performance.now();
    st.raf = requestAnimationFrame(tick);
  }
  function stopLoop() { cancelAnimationFrame(st.raf); st.raf = 0; }
  function tick(now) {
    st.raf = 0;
    const dt = Math.min(0.1, (now - st.last) / 1000);
    st.last = now;
    let keepAlive = false;
    if (st.mode === 'walking') {
      const f = floor();
      st.targetX = clampX(st.targetX, f);
      const speed = size() * (st.run ? 2.3 : 1.05);
      const dx = st.targetX - st.x;
      const step = Math.sign(dx) * Math.min(Math.abs(dx), speed * dt);
      st.x += step;
      st.y = topFor(f);
      place();
      if (Math.abs(st.targetX - st.x) < 0.5) arrive();
      else keepAlive = true;
    } else if (st.mode === 'falling') {
      const f = floor(), ground = topFor(f);
      const minX = 0, maxX = Math.max(0, window.innerWidth - size());
      st.vx *= Math.exp(-0.55 * dt);
      st.vy = Math.min(2400, st.vy + 2600 * dt);
      st.x += st.vx * dt;
      st.y += st.vy * dt;
      if (st.x < minX && st.vx < 0) {
        const impactVx = Math.abs(st.vx);
        st.x = minX;
        st.vx = impactVx * 0.62;
        st.ring.vx -= Math.min(750, impactVx) * 0.45;
        if (st.vx > 80) { st.facing = 1; mascot.setFacing(1); }
      } else if (st.x > maxX && st.vx > 0) {
        const impactVx = Math.abs(st.vx);
        st.x = maxX;
        st.vx = -impactVx * 0.62;
        st.ring.vx += Math.min(750, impactVx) * 0.45;
        if (st.vx < -80) { st.facing = -1; mascot.setFacing(-1); }
      }
      if (st.y < 0 && st.vy < 0) {
        const impactVy = Math.abs(st.vy);
        st.y = 0;
        st.vy = impactVy * 0.45;
        st.ring.vy -= Math.min(750, impactVy) * 0.4;
      }
      if (st.y >= ground && st.vy >= 0) {
        st.y = ground;
        const impactVy = st.vy;
        const impactVx = st.vx;
        if (Math.abs(impactVx) > 180 && impactVy > 220) {
          st.vy = -Math.min(700, impactVy * 0.36);
          st.vx = impactVx * 0.72;
          place();
          st.ring.vy += Math.min(950, impactVy) * 0.45;
          keepAlive = true;
        } else {
          st.vx = 0;
          st.vy = 0;
          place();
          land();
          // 着地で体が急停止した分の運動量を輪っかへ渡し、上から下・進行方向へバウンドさせる。
          st.ring.vy += Math.min(950, impactVy) * 0.55;
          if (Math.abs(impactVx) > 40) {
            st.ring.vx += Math.max(-700, Math.min(700, impactVx * 0.45));
          }
        }
      } else { place(); keepAlive = true; }
    } else if (st.mode === 'dragging') {
      keepAlive = true;
    }
    const ringActive = stepRing(dt);
    if (keepAlive || ringActive) st.raf = requestAnimationFrame(tick);
  }
  function walkTo(x, { run = false } = {}) {
    const f = floor();
    st.targetX = clampX(x, f);
    if (Math.abs(st.targetX - st.x) < 2) return false;
    st.mode = 'walking'; st.run = run;
    st.facing = st.targetX > st.x ? 1 : -1;
    mascot.setFacing(st.facing);
    mascot.setEmotion(run ? 'happy' : 'neutral');
    mascot.setAction(run ? 'run' : 'walk');
    mascot.look(0.6, 0.1);
    startLoop();
    return true;
  }
  function arrive() {
    st.mode = 'idle'; st.targetX = null;
    mascot.look(null);
    mascot.setState(st.petit);
    schedule();
  }
  function stopWalking() {
    if (st.mode !== 'walking') return;
    st.mode = 'idle'; mascot.look(null);
  }
  function fall(vx = 0, vy = 0) {
    st.mode = 'falling';
    st.vx = vx;
    st.vy = vy;
    if (Math.abs(vx) > 80) {
      st.facing = vx > 0 ? 1 : -1;
      mascot.setFacing(st.facing);
    }
    startLoop();
  }
  // 画面外に大きく離れすぎているときだけ、画面端のすぐ外まで寄せてから歩いて戻す。
  function bringNearViewport(f) {
    const s = size();
    const offLeft = Math.min(f.min, 0) - s;
    const offRight = Math.max(f.max, window.innerWidth) + s * 0.2;
    if (st.x < offLeft) { st.x = offLeft; st.ring.px = st.x; place(); }
    else if (st.x > offRight) { st.x = offRight; st.ring.px = st.x; place(); }
  }
  function walkBackTo(target, f) {
    bringNearViewport(f);
    return walkTo(target, { run: Math.abs(target - st.x) > size() * 2.5 });
  }
  function land() {
    st.mode = 'idle';
    mascot.setState(st.petit);
    mascot.react('joy', 'land', 700);
    const f = floor();
    if (st.x < f.min || st.x > f.max || !spotFree(st.x, st.y)) {
      setTimeout(() => { if (st.mode === 'idle') walkBackTo(pickTarget() ?? clampX(st.x, f), f); }, 750);
    } else schedule();
  }

  // ------------------------------------------------------------ behaviour
  const idleish = () => st.petit === 'idle';
  function schedule(ms = 3500 + Math.random() * 8000) {
    clearTimeout(st.timer);
    st.timer = setTimeout(behave, ms);
  }
  function behave() {
    if (!mascot || document.hidden) return;
    if (st.mode !== 'idle' || !idleish()) { schedule(); return; }
    if (Date.now() - st.lastInput > SLEEP_AFTER_MS) { setPetit('sleep'); return; }
    if (canMove() && Math.random() < 0.55) {
      if (prefs.roam) {
        const x = pickTarget();
        if (x != null && walkTo(x, { run: Math.random() < 0.12 })) return;
      }
      const b = M.pickWeighted(M.IDLE_LIFE);
      mascot.react(b.emotion, b.action, b.ms);
    }
    schedule();
  }
  function relayout() {
    if (!mascot || st.mode !== 'idle') return;
    const f = floor(), ground = topFor(f);
    const x = clampX(st.x, f);
    if (ground > st.y + 4 && canMove()) {
      bringNearViewport(f);
      fall();
      return;
    }
    if (canMove() && Math.abs(x - st.x) >= 2) {
      if (Math.abs(ground - st.y) > 0.5) { st.y = ground; st.ring.py = st.y; place(); }
      if (walkBackTo(x, f)) return;
    }
    if (Math.abs(ground - st.y) > 0.5 || x !== st.x) { st.x = x; st.y = ground; place(); st.ring.px = st.x; st.ring.py = st.y; }
  }

  function alignBubble() {
    if (!bubble) return;
    const width = bubble.offsetWidth || Math.min(260, Math.max(80, bubble.textContent.length * 12 + 22));
    const center = st.x + size() / 2;
    const margin = 8;
    const maxW = Math.max(margin * 2, window.innerWidth || 0);
    let shift = 0;
    if (center - width / 2 < margin) shift = margin - (center - width / 2);
    else if (center + width / 2 > maxW - margin) shift = (maxW - margin) - (center + width / 2);
    const maxShift = Math.max(0, width / 2 - 14);
    shift = Math.max(-maxShift, Math.min(maxShift, Math.round(shift)));
    bubble.style.setProperty('--pmw-bubble-shift', `${shift}px`);
  }

  function say(text, msOrOptions = 2400) {
    if (!bubble || !text) return false;
    const opts = typeof msOrOptions === 'object' && msOrOptions !== null ? msOrOptions : { ms: msOrOptions };
    const ms = Number.isFinite(opts.ms) ? opts.ms : (opts.notice ? 6500 : 2400);
    bubble.textContent = String(text);
    bubble.classList.toggle('pmw-bubble--notice', Boolean(opts.notice));
    alignBubble();
    bubble.classList.add('pmw-show');
    if (opts.notice && st.petit === 'sleep') wake();
    if (opts.emotion && opts.action && st.mode !== 'dragging' && st.mode !== 'falling') {
      mascot?.react(opts.emotion, opts.action, opts.reactMs ?? 700);
    }
    clearTimeout(st.bubbleTimer);
    st.bubbleTimer = setTimeout(() => {
      bubble.classList.remove('pmw-show', 'pmw-bubble--notice');
    }, ms);
    return true;
  }

  function notify(text, options = {}) {
    return say(text, { ms: 6500, notice: true, emotion: 'curious', action: 'hop', reactMs: 700, ...options });
  }

  function setPetit(name) {
    const def = M.STATES[name];
    if (!def || !mascot) return;
    if (def.transient) {
      // 成功・エラーは一時的。基準は待機へ戻す。
      st.petit = 'idle';
      mascot.setState('idle');
      if (st.mode === 'walking') stopWalking();
      mascot.setState(name);
      if (def.caption) say(def.caption);
      schedule(def.transient + 1500);
      return;
    }
    const was = st.petit;
    st.petit = name;
    if (name !== 'idle') stopWalking();
    mascot.setState(name);
    if (def.caption && was !== name) say(def.caption);
    if (name === 'idle') schedule();
  }

  function wake() {
    st.lastInput = Date.now();
    if (st.petit !== 'sleep') return;
    setPetit('idle');
    mascot.react('surprised', 'surprise', 900);
  }

  // ------------------------------------------------------------ input
  const REACTIONS = [
    { emotion: 'joy', action: 'jump', text: 'えへへ' },
    { emotion: 'love', action: 'hop' },
    { emotion: 'surprised', action: 'surprise', text: 'わっ' },
    { emotion: 'proud', action: 'dance', ms: 1600 },
    { emotion: 'happy', action: 'turn', text: 'なあに？' },
  ];
  function onClick() {
    if (st.petit === 'sleep') { wake(); return; }
    const now = Date.now();
    st.clicks = st.clicks.filter((t) => now - t < 2500).concat(now);
    if (st.clicks.length >= 5) {
      st.clicks = [];
      mascot.react('angry', 'shake', 1500); say('もう！');
      return;
    }
    const r = REACTIONS[Math.floor(Math.random() * REACTIONS.length)];
    stopWalking();
    mascot.react(r.emotion, r.action, r.ms);
    if (r.text && Math.random() < 0.6) say(r.text, 1600);
    schedule();
  }
  const THROW_WINDOW_MS = 90;
  const THROW_MIN_SPEED = 120;
  const THROW_MAX_SPEED = 2400;
  function recordDragSample(d, x, y, now) {
    d.samples.push({ x, y, t: now });
    while (d.samples.length > 2 && now - d.samples[0].t > THROW_WINDOW_MS) d.samples.shift();
  }
  function computeThrowVelocity(d, now) {
    const samples = d?.samples;
    if (!samples || samples.length < 2) return { vx: 0, vy: 0 };
    const last = samples[samples.length - 1];
    if (now - last.t > THROW_WINDOW_MS) return { vx: 0, vy: 0 };
    let first = samples[0];
    for (let i = samples.length - 2; i >= 0; i--) {
      first = samples[i];
      if (last.t - first.t >= 20) break;
    }
    const dt = (last.t - first.t) / 1000;
    if (dt < 0.008) return { vx: 0, vy: 0 };
    let vx = (last.x - first.x) / dt;
    let vy = (last.y - first.y) / dt;
    const speed = Math.hypot(vx, vy);
    if (speed < THROW_MIN_SPEED) return { vx: 0, vy: 0 };
    if (speed > THROW_MAX_SPEED) {
      const scale = THROW_MAX_SPEED / speed;
      vx *= scale;
      vy *= scale;
    }
    return { vx, vy };
  }
  function onPointerDown(event) {
    if (event.button !== 0) return;
    holder.setPointerCapture(event.pointerId);
    st.drag = { id: event.pointerId, sx: event.clientX, sy: event.clientY, active: false, samples: [] };
  }
  function onPointerMove(event) {
    const d = st.drag;
    if (!d || d.id !== event.pointerId) return;
    if (!d.active && Math.hypot(event.clientX - d.sx, event.clientY - d.sy) < 6) return;
    const now = performance.now();
    if (!d.active) {
      d.active = true;
      stopWalking(); clearTimeout(st.timer);
      st.mode = 'dragging';
      st.vx = 0; st.vy = 0;
      st.ring.px = st.x; st.ring.py = st.y;
      mascot.clearReaction();
      mascot.setEmotion('surprised'); mascot.setAction('dangle');
      holder.classList.add('pmw-dragging');
      if (canMove()) startLoop();
    }
    st.x = event.clientX - size() / 2;
    st.y = event.clientY - size() * 0.18;
    recordDragSample(d, st.x, st.y, now);
    place();
  }
  function onPointerUp(event) {
    const d = st.drag;
    if (!d || d.id !== event.pointerId) return;
    st.drag = null;
    holder.classList.remove('pmw-dragging');
    st.lastInput = Date.now();
    if (!d.active) { onClick(); return; }
    const { vx, vy } = event.type === 'pointercancel' ? { vx: 0, vy: 0 } : computeThrowVelocity(d, performance.now());
    let launchVy = vy;
    if (st.y >= topFor(floor()) - 2 && launchVy >= 0 && Math.abs(vx) > 180) {
      launchVy = -Math.min(420, Math.abs(vx) * 0.32);
    }
    if (canMove()) fall(vx, launchVy);
    else {
      st.x = clampX(st.x, { min: 0, max: Math.max(0, window.innerWidth - size()) });
      st.vx = 0; st.vy = 0; st.y = topFor(floor()); place(); resetRingPhysics(); land();
    }
  }
  function onPointerEnter() {
    if (st.mode === 'idle' && idleish() && !st.drag) mascot.react('happy', 'wiggle', 900);
  }

  // 視線はカーソルを追う（rAFで間引き）。
  function updateLook() {
    st.lookQueued = false;
    if (!mascot || st.mode !== 'idle' || !st.pointer || !idleish()) return;
    const s = size();
    const cx = st.x + s / 2, cy = st.y + s * 0.55;
    const dx = st.pointer.x - cx, dy = st.pointer.y - cy;
    if (Math.hypot(dx, dy) > 420) { mascot.look(null); return; }
    mascot.look((dx / 160) * st.facing, dy / 160);
  }
  function onGlobalPointerMove(event) {
    st.pointer = { x: event.clientX, y: event.clientY };
    st.lastInput = Date.now();
    if (!st.lookQueued) { st.lookQueued = true; requestAnimationFrame(updateLook); }
  }
  function onGlobalInput() { if (st.petit === 'sleep') wake(); else st.lastInput = Date.now(); }
  function onFocusIn(event) {
    if (isChatInput(event.target) && (st.petit === 'idle' || st.petit === 'sleep')) { wake(); setPetit('typing'); }
  }
  function onFocusOut(event) {
    if (isChatInput(event.target) && st.petit === 'typing') setPetit('idle');
  }
  function onSignal(event) {
    const name = event.detail?.state;
    if (typeof name !== 'string' || !M.STATES[name]) return;
    st.lastInput = Date.now();
    // 入力中に「待機」が来ても、まだ入力欄にいるなら入力中を保つ。
    if (name === 'idle' && isChatInput(document.activeElement)) { setPetit('typing'); return; }
    setPetit(name);
  }
  function onVisibility() {
    if (!mascot) return;
    mascot.pause(document.hidden);
    if (document.hidden) { stopLoop(); clearTimeout(st.timer); }
    else { if (st.mode === 'walking' || st.mode === 'falling') startLoop(); else schedule(); }
  }
  const applyLite = () => mascot?.setLite(document.documentElement.dataset.petitPerformance === 'lite');

  const listeners = [];
  function on(target, type, fn, opts) { target.addEventListener(type, fn, opts); listeners.push(() => target.removeEventListener(type, fn, opts)); }

  // ------------------------------------------------------------ mount
  function mount() {
    if (layer || !document.body) return;
    layer = document.createElement('div');
    layer.className = 'pmw-layer';
    layer.setAttribute('aria-hidden', 'true');
    holder = document.createElement('div');
    holder.className = 'pmw-holder';
    holder.title = 'プティちゃん（クリックで反応・ドラッグで移動）';
    bubble = document.createElement('div');
    bubble.className = 'pmw-bubble';
    holder.append(bubble);
    layer.append(holder);
    document.body.append(layer);
    mascot = M.create(holder, { size: size(), colors: colorOptions(), motion: prefs.motion });
    holder.style.setProperty('--pmw-size', `${size()}px`);
    applyLite();
    const f = floor();
    st.x = f.max - size() * 0.3; st.y = topFor(f); st.facing = -1;
    if (!(st.x >= f.min)) st.x = f.min;
    mascot.setFacing(-1);
    place();
    resetRingPhysics();
    on(holder, 'pointerdown', onPointerDown);
    on(holder, 'pointermove', onPointerMove);
    on(holder, 'pointerup', onPointerUp);
    on(holder, 'pointercancel', onPointerUp);
    on(holder, 'pointerenter', onPointerEnter);
    on(window, 'pointermove', onGlobalPointerMove, { passive: true });
    on(window, 'keydown', onGlobalInput, { passive: true, capture: true });
    on(window, 'pointerdown', onGlobalInput, { passive: true, capture: true });
    on(window, 'wheel', onGlobalInput, { passive: true });
    on(window, 'resize', relayout, { passive: true });
    on(window, 'petit:performance-change', applyLite);
    on(document, 'focusin', onFocusIn);
    on(document, 'focusout', onFocusOut);
    on(document, 'petit:mascot', onSignal);
    on(document, 'visibilitychange', onVisibility);
    // 画面切替・入力欄の伸縮などに追従（待機中だけ、1秒に1回の軽い計測）。
    st.relayoutTimer = setInterval(() => { if (!document.hidden) relayout(); }, 1000);
    // 入場: 画面端からひょっこり歩いてくる。
    if (canMove() && prefs.roam) {
      st.x = f.max + size(); place(); resetRingPhysics();
      setTimeout(() => walkTo(f.max - size() * 0.6), 600);
    } else schedule();
  }
  function unmount() {
    while (listeners.length) listeners.pop()();
    stopLoop(); clearTimeout(st.timer); clearTimeout(st.bubbleTimer); clearInterval(st.relayoutTimer);
    resetRingPhysics();
    mascot?.destroy(); layer?.remove();
    layer = holder = bubble = mascot = null;
    st.mode = 'idle'; st.petit = 'idle';
  }
  function applyPrefs() {
    if (!prefs.enabled) { unmount(); return; }
    if (!layer) { mount(); return; }
    mascot.setColors(colorOptions());
    mascot.setSize(size());
    mascot.setMotion(prefs.motion);
    holder.style.setProperty('--pmw-size', `${size()}px`);
    if (!prefs.roam || !canMove()) stopWalking();
    relayout();
  }

  // ------------------------------------------------------------ settings card
  let card = null;
  function segmented(label, key, values) {
    const wrap = document.createElement('div');
    wrap.className = 'petit-preference-group';
    const title = document.createElement('span'); title.textContent = label;
    const group = document.createElement('div');
    group.className = 'petit-segmented-control';
    group.setAttribute('role', 'group'); group.setAttribute('aria-label', label);
    for (const [value, text] of values) {
      const b = document.createElement('button');
      b.type = 'button'; b.textContent = text;
      b.dataset.pmwPref = key; b.dataset.pmwValue = JSON.stringify(value);
      b.addEventListener('click', () => setPrefs({ [key]: value }));
      group.append(b);
    }
    wrap.append(title, group);
    return wrap;
  }
  function installSettingsCard() {
    const grid = document.querySelector('[data-view-panel="settings"] .settings-grid');
    if (!grid || grid.querySelector('[data-petit-mascot-card]')) return;
    card = document.createElement('section');
    card.className = 'settings-card petit-preference-card pmw-card';
    card.dataset.petitMascotCard = 'true';
    const head = document.createElement('div');
    head.className = 'settings-card__head';
    const h = document.createElement('h3'); h.textContent = 'プティちゃん';
    const p = document.createElement('p'); p.textContent = '画面を歩き回るマスコットの表示・大きさ・色を変えます。この端末のブラウザにだけ保存します。';
    const headText = document.createElement('div'); headText.append(h, p); head.append(headText);
    const preview = document.createElement('div'); preview.className = 'pmw-card-preview';
    const groups = document.createElement('div'); groups.className = 'petit-preference-groups';
    groups.append(
      segmented('表示', 'enabled', [[false, 'OFF'], [true, 'ON']]),
      segmented('歩き回る', 'roam', [[false, 'OFF'], [true, 'ON']]),
      segmented('動き', 'motion', [['auto', 'OSに従う'], ['full', '常に動かす'], ['reduced', '止める']]),
    );
    const sizeRow = document.createElement('label');
    sizeRow.className = 'pmw-row';
    sizeRow.innerHTML = '<span>大きさ</span><input type="range" min="40" max="160" step="4" data-pmw-size><output data-pmw-size-out></output>';
    sizeRow.querySelector('input').addEventListener('input', (e) => setPrefs({ size: Number(e.target.value) }));
    const swatches = document.createElement('div');
    swatches.className = 'pmw-swatches';
    swatches.setAttribute('role', 'group'); swatches.setAttribute('aria-label', 'カラー');
    for (const [key, preset] of Object.entries(M.PRESETS)) {
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'pmw-swatch'; b.title = preset.label; b.setAttribute('aria-label', preset.label);
      b.dataset.pmwPreset = key;
      b.style.setProperty('--sw-body', preset.body); b.style.setProperty('--sw-ring', preset.ring);
      b.addEventListener('click', () => setPrefs({ preset: key, body: '', ring: '' }));
      swatches.append(b);
    }
    const colorRow = document.createElement('div');
    colorRow.className = 'pmw-row';
    colorRow.innerHTML = '<span>カラー</span><label>本体 <input type="color" data-pmw-color="body"></label><label>輪 <input type="color" data-pmw-color="ring"></label>';
    colorRow.querySelectorAll('input').forEach((input) => input.addEventListener('input', () => setPrefs({ [input.dataset.pmwColor]: input.value })));
    const links = document.createElement('p');
    links.className = 'petit-preference-note';
    links.innerHTML = '表情と動きの一覧は <a href="/static/mascot/gallery.html" target="_blank" rel="noopener">プティちゃんギャラリー</a> で確認できます。クリックで反応、ドラッグで持ち上げられます。';
    card.append(head, preview, groups, sizeRow, swatches, colorRow, links);
    grid.prepend(card);
    const pm = M.create(preview, { size: 64 });
    card.pmwPreview = pm;
    M.startIdleLife(pm, { canAct: () => card?.isConnected && !document.hidden, minMs: 2500, maxMs: 6000 });
    syncSettingsCard();
  }
  function syncSettingsCard() {
    if (!card?.isConnected) return;
    card.querySelectorAll('[data-pmw-pref]').forEach((b) => {
      b.setAttribute('aria-pressed', String(JSON.stringify(prefs[b.dataset.pmwPref]) === b.dataset.pmwValue));
    });
    const range = card.querySelector('[data-pmw-size]');
    range.value = String(prefs.size);
    card.querySelector('[data-pmw-size-out]').textContent = `${prefs.size}px`;
    const colors = M.resolveColors(colorOptions());
    card.querySelector('[data-pmw-color="body"]').value = colors.body;
    card.querySelector('[data-pmw-color="ring"]').value = colors.ring;
    card.querySelectorAll('[data-pmw-preset]').forEach((b) => b.setAttribute('aria-pressed', String(!prefs.body && !prefs.ring && b.dataset.pmwPreset === prefs.preset)));
    card.pmwPreview?.setColors(colorOptions());
    card.pmwPreview?.setMotion(prefs.motion);
  }

  function boot() {
    applyPrefs();
    installSettingsCard();
    document.addEventListener('click', (event) => {
      const tab = event.target instanceof Element ? event.target.closest('[data-view="settings"]') : null;
      if (tab) queueMicrotask(installSettingsCard);
    }, true);
    window.dispatchEvent(new CustomEvent('petit:mascot-web-ready'));
  }

  window.PetitMascotWeb = Object.freeze({
    prefs: () => ({ ...prefs }),
    setPrefs,
    mascot: () => mascot,
    say,
    notify,
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot, { once: true });
  else boot();
})();
