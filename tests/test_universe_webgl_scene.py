from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"


class UniverseWebglSceneTests(unittest.TestCase):
    def test_scene_uses_real_threejs_camera_and_controls(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        self.assertIn('const THREE_VERSION = "0.185.1"', source)
        self.assertIn("new THREE.WebGLRenderer", source)
        self.assertIn("new THREE.PerspectiveCamera", source)
        self.assertIn("const createCameraController = (camera, element) =>", source)
        self.assertNotIn("OrbitControls.js", source)
        self.assertIn("state.controls.target", source)
        self.assertIn("state.camera.position", source)
        self.assertNotIn("CSS2DRenderer", source)

    def test_planets_and_connections_are_real_scene_objects(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        self.assertIn("new THREE.SphereGeometry", source)
        self.assertIn("new THREE.MeshStandardMaterial", source)
        self.assertIn("new THREE.Line", source)
        self.assertIn("createConnection", source)
        self.assertIn("parentPosition", source)
        self.assertIn("childPosition", source)
        self.assertIn("TaskSystem:", source)

    def test_hierarchy_is_normalized_from_parent_and_root_ids(self) -> None:
        source = (FRONTEND / "universe-webgl-hierarchy.js").read_text(encoding="utf-8")
        self.assertIn("parent_task_id", source)
        self.assertIn("parent_external_id", source)
        self.assertIn("root_task_id", source)
        self.assertIn("const buildHierarchy", source)
        self.assertIn("rootByAlias", source)
        self.assertIn("childrenByRoot", source)
        self.assertIn("univ-webgl-action-bridge", source)
        self.assertIn("original?.click?.()", source)
        self.assertIn('get("renderer") === "css"', source)

    def test_task_selection_uses_raycast_and_lightweight_selection_api(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        bridge = (FRONTEND / "universe-webgl-bridge.js").read_text(encoding="utf-8")
        self.assertIn("new THREE.Raycaster", source)
        self.assertIn("intersectObjects", source)
        self.assertIn("window.PetitUniverse?.selectTask?.(entry.taskId)", source)
        self.assertIn("if (!selectedByUniverse)", source)
        self.assertIn('document.body.classList.add("petit-univ-manage-open")', source)
        self.assertIn("selectEntry", source)
        self.assertIn("focusEntry", source)
        self.assertIn("ensureDetailPortal", bridge)
        self.assertIn("document.body.appendChild(detail)", bridge)
        self.assertIn('detail.classList.add("univ-detail-portal")', bridge)

    def test_webgl_input_is_owned_by_camera_controller_and_taps_are_not_drags(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        css = (FRONTEND / "universe-webgl-scene.css").read_text(encoding="utf-8")

        self.assertIn("state.controls = createCameraController(state.camera, state.inputSurface)", source)
        self.assertIn('state.renderer.domElement.classList.add("univ-webgl-canvas")', source)
        self.assertIn("state.inputSurface = state.renderer.domElement", source)
        # Only pointers that belong to the gesture move the camera (no "ガガガ").
        self.assertIn("const point = pointers.get(event.pointerId);\n      if (!point) return;", source)
        # A finger landing on an overlay during a gesture joins it instead of clicking.
        self.assertIn('document.addEventListener("pointerdown", onDocumentPointerDown, true)', source)
        # After a pinch, the remaining finger is locked until all fingers lift.
        self.assertIn('return multiTouched ? "locked" : "rotate";', source)
        self.assertIn('mode = pointers.size >= 2 ? "pinch" : "locked";', source)
        # Taps come from the controller: single pointer, within slop and time, never multi-touch.
        self.assertIn("tapSlop: { touch: 10, pen: 8, mouse: 5 }", source)
        self.assertIn("&& !multiTouched", source)
        self.assertIn('state.controls.addEventListener("tap"', source)
        self.assertIn('input.addEventListener("wheel"', source)
        self.assertNotIn(".univ-webgl-input", css)
        self.assertIn("overscroll-behavior: contain", css)

    def test_hidden_legacy_dom_never_intercepts_canvas_input(self) -> None:
        css = (FRONTEND / "universe-webgl-scene.css").read_text(encoding="utf-8")
        self.assertIn(".petit-univ-webgl-ready .univ-viewport #constellation-grid.univ-space * {\n  pointer-events: none !important;", css)

    def test_tap_picking_ignores_empty_sky_near_labels(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        self.assertIn("const LABEL_MIN_HIT_OPACITY = 0.5;", source)
        self.assertIn("labelTextRange.selectNodeContents(textNode);", source)
        self.assertIn("const TOUCH_MIN_TARGET_RADIUS = 16;", source)
        self.assertIn("if (screenRadius >= TOUCH_MIN_TARGET_RADIUS) continue;", source)

    def test_automatic_overview_fit_never_undoes_user_camera_gestures(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")

        # Gestures mark the camera as user-owned and stop competing tweens.
        self.assertIn("state.cameraInteracting = true;", source)
        self.assertIn("state.userCameraMoved = true;", source)
        self.assertIn("if (state.cameraInteracting) {", source)
        # Resize (mobile address bar, rail) and layout changes only refit automatically.
        self.assertIn("if (state.cameraInteracting || state.userCameraMoved) return false;", source)
        self.assertIn("!state.selectedTaskId) fitOverviewAutomatically();", source)
        self.assertNotIn("!state.selectedTaskId) resetCamera();", source)
        # Explicit reset hands the camera back to the automatic overview.
        self.assertIn("const resetCamera = () => {\n    state.userCameraMoved = false;", source)

    def test_labels_remain_dom_text_instead_of_canvas_textures(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        css = (FRONTEND / "universe-webgl-scene.css").read_text(encoding="utf-8")
        self.assertIn('document.createElement("button")', source)
        self.assertIn("labelProjected.copy(labelWorld).project(state.camera)", source)
        self.assertIn("univ-webgl-label-layer", source)
        self.assertIn(".univ-webgl-label", css)
        self.assertNotIn("CanvasTexture", source)
        self.assertNotIn("SpriteMaterial", source)

    def test_labels_pass_pointer_events_to_canvas_while_supporting_tap_selection(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        css = (FRONTEND / "universe-webgl-scene.css").read_text(encoding="utf-8")

        self.assertIn("findLabelAt", source)
        self.assertIn("closestEntry = entry", source)
        self.assertIn("const labelEntry = findLabelAt(clientX, clientY, pointerType);", source)
        self.assertIn('element.classList.toggle("is-hovered", Boolean(labelEntry && entry === labelEntry))', source)
        self.assertIn("event.stopPropagation()", source)
        self.assertIn(".univ-webgl-label.is-hovered", css)
        self.assertIn("pointer-events: none;", css)

    def test_webgl_renders_on_demand_without_permanent_animation_loop(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        preferences = (FRONTEND / "petit-ui-preferences.js").read_text(encoding="utf-8")

        self.assertNotIn("setAnimationLoop(animate)", source)
        self.assertIn("function requestRender", source)
        self.assertIn("if (tweening) requestRender()", source)
        self.assertIn('dataset.petitPerformance === "lite"', source)
        self.assertIn('new CustomEvent("petit:performance-change"', preferences)

    def test_task_mutations_animate_exit_and_spatial_reflow_on_demand(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        app = (FRONTEND / "universe-app.js").read_text(encoding="utf-8")
        self.assertIn("animateTaskExit", source)
        self.assertIn("previousPositions", source)
        self.assertIn("fromPosition", source)
        self.assertIn("toPosition", source)
        self.assertIn("await animateTaskExit(task)", app)
        self.assertIn('action?.name === "complete_task"', app)
        self.assertIn('dataset.petitPerformance !== "lite"', source)
        self.assertNotIn("setAnimationLoop(animate)", source)

    def test_task_name_labels_are_clickable_selection_targets(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        css = (FRONTEND / "universe-webgl-scene.css").read_text(encoding="utf-8")
        self.assertIn('element.addEventListener("click"', source)
        self.assertIn("selectEntry(entry)", source)
        self.assertIn("pointer-events: auto", css)
        self.assertIn("cursor: pointer", css)

    def test_css_scene_is_only_hidden_after_webgl_is_ready(self) -> None:
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        css = (FRONTEND / "universe-webgl-scene.css").read_text(encoding="utf-8")
        self.assertIn('document.body.classList.add("petit-univ-webgl-ready")', source)
        self.assertIn(".petit-univ-webgl-ready .univ-viewport #constellation-grid.univ-space", css)
        self.assertIn("opacity: 0 !important", css)
        self.assertIn("従来表示を使用しています", source)

    def test_existing_hud_is_delegated_to_webgl_camera(self) -> None:
        source = (FRONTEND / "universe-webgl-bridge.js").read_text(encoding="utf-8")
        self.assertIn("handleHudAction", source)
        self.assertIn('action === "zoom-in"', source)
        self.assertIn('action === "zoom-out"', source)
        self.assertIn('action === "overview"', source)
        self.assertIn("event.stopImmediatePropagation()", source)
        self.assertIn("stopLegacyCameraInput", source)
        self.assertIn("window.PetitUnivSpace?.reset?.()", source)

    def test_webgl_context_loss_falls_back_and_rebuilds(self) -> None:
        source = (FRONTEND / "universe-webgl-bridge.js").read_text(encoding="utf-8")
        self.assertIn('addEventListener("webglcontextlost"', source)
        self.assertIn('addEventListener("webglcontextrestored"', source)
        self.assertIn('classList.remove("petit-univ-webgl-ready", "petit-univ-manage-open")', source)
        self.assertIn("webgl()?.rebuild?.()", source)
        self.assertIn("従来表示へ切り替えました", source)

    def test_bootstrap_loads_hierarchy_before_scene_and_supports_css_fallback(self) -> None:
        source = (FRONTEND / "petit-version.js").read_text(encoding="utf-8")
        self.assertIn("const loadWebGLScene = () =>", source)
        self.assertIn(
            'loadScript("/static/universe-webgl-hierarchy.js", "universe-webgl-hierarchy", loadWebGLScene)',
            source,
        )
        self.assertIn("/static/universe-webgl-scene.css", source)
        self.assertIn("/static/universe-webgl-bridge.js", source)
        self.assertIn('script.type = "module"', source)
        self.assertIn('get("renderer") === "css"', source)
        self.assertIn("if (forceCssRenderer) return", source)

    def test_service_worker_caches_local_and_remote_webgl_assets(self) -> None:
        source = (FRONTEND / "service-worker.js").read_text(encoding="utf-8")
        self.assertIn('CACHE_NAME = `petit-shell-v${self.PETIT_ASSET_VERSION}-webgl1-voice2-motion1`', source)
        self.assertIn('importScripts("/static/petit-version.js")', source)
        self.assertIn('"/static/universe-webgl-scene.css"', source)
        self.assertIn('"/static/universe-webgl-hierarchy.js"', source)
        self.assertIn('"/static/universe-webgl-scene.js"', source)
        self.assertIn('"/static/universe-webgl-bridge.js"', source)
        self.assertIn('"/static/universe-render-scheduler.js"', source)
        self.assertIn('THREE_CDN_ORIGIN = "https://esm.sh"', source)
        self.assertIn('THREE_CDN_PREFIX = "/three@0.185.1"', source)
        self.assertIn("isThreeModule", source)

    def test_star_field_renders_circular_galaxy_particles_without_heavy_textures(self) -> None:
        """WebGLの星フィールドがテクスチャ負荷をかけずに円形ライトの銀河パーティクルを構築していることを検証する。"""
        source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        self.assertIn("createStarField", source)
        self.assertIn("PETIT_Star_Field", source)
        self.assertIn("gl_PointCoord", source)
        self.assertIn("if (dist > 0.5) discard;", source)
        self.assertIn("THREE.AdditiveBlending", source)

    def test_pointer_release_reaches_camera_controller_and_css_space_is_guarded(self) -> None:
        """pointerup/cancelがwindowのカメラ入力へ届き、WebGL稼働時にCSSカメラが干渉しないことを検証する。"""
        scene_source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        space_source = (FRONTEND / "univ-space.js").read_text(encoding="utf-8")

        self.assertIn('window.addEventListener("pointerup", onPointerEnd);', scene_source)
        self.assertIn('window.addEventListener("pointercancel", onPointerEnd);', scene_source)
        self.assertIn('if (document.body.classList.contains("petit-univ-webgl-ready")', space_source)

    def test_planet_color_uses_due_state_and_parent_size_uses_priority(self) -> None:
        """惑星色が期限状態(dueState)で決まり、親惑星サイズが優先度別、ラベル文字色指定が削除されていることを検証する。"""
        scene_source = (FRONTEND / "universe-webgl-scene.js").read_text(encoding="utf-8")
        scene_css = (FRONTEND / "universe-webgl-scene.css").read_text(encoding="utf-8")
        space_css = (FRONTEND / "univ-space.css").read_text(encoding="utf-8")

        self.assertIn("DUE_PLANET_COLORS", scene_source)
        for key in ("overdue:", '"near-3":', '"near-7":', "far:", "none:"):
            self.assertIn(key, scene_source)
        self.assertIn('colorFor(entry.taskId || entry.title, type, entry.dueState || "")', scene_source)

        self.assertIn("PARENT_RADIUS_BY_PRIORITY", scene_source)
        self.assertIn("high: 1.6", scene_source)
        self.assertIn("mid: 1.32", scene_source)
        self.assertIn("low: 1.08", scene_source)
        self.assertIn('createPlanet(model, parentRadiusFor(model.priority), "parent")', scene_source)
        self.assertIn('createPlanet(child, 0.62, "child")', scene_source)

        self.assertNotIn("element.dataset.dueState", scene_source)
        self.assertNotIn('.univ-webgl-label[data-due-state=', scene_css)
        self.assertNotIn('.constellation-card__heading strong { color:', space_css)
        self.assertNotIn('.universe-task__title { color:', space_css)

    def test_hierarchy_normalization_preserves_due_state_and_priority(self) -> None:
        """WebGL階層正規化がタスクのdueStateとpriorityをDOMノードへ引き継ぐことを検証する。"""
        hierarchy_path = FRONTEND / "universe-webgl-hierarchy.js"
        source = hierarchy_path.read_text(encoding="utf-8")
        self.assertIn("applyTaskMetadata", source)
        self.assertIn("node.dataset.priority = priority", source)
        self.assertIn("node.dataset.dueState = dueState", source)

        node_bin = shutil.which("node")
        if not node_bin:
            return

        script = f"""
const fs = require("fs");
const vm = require("vm");

const makeElement = (tag) => ({{
  tagName: tag.toUpperCase(),
  dataset: {{}},
  attributes: {{}},
  children: [],
  listeners: {{}},
  isConnected: true,
  className: "",
  classList: {{ add() {{}} }},
  textContent: "",
  hidden: false,
  setAttribute(k, v) {{ this.attributes[k] = String(v); }},
  addEventListener(type, fn) {{ (this.listeners[type] ||= []).push(fn); }},
  append(...nodes) {{ this.children.push(...nodes); }},
  appendChild(node) {{ this.children.push(node); return node; }},
  replaceChildren(...nodes) {{
    this.children = nodes.flatMap((n) => (n && n.isFragment ? n.children : [n]));
  }},
  querySelector(selector) {{
    if (selector === ':scope > .univ-task-system[data-webgl-normalized="true"]') {{
      return this.children.find((c) => c.dataset?.webglNormalized === "true") || null;
    }}
    return null;
  }},
  querySelectorAll() {{ return []; }},
}});

const grid = makeElement("div");
grid.id = "constellation-grid";
const body = makeElement("body");

const tokyoDate = (offsetDays) => {{
  const d = new Date(Date.now() + offsetDays * 86400000);
  return d.toLocaleDateString("sv-SE", {{ timeZone: "Asia/Tokyo" }});
}};

const tasks = [
  {{ id: "root-overdue", title: "Root Overdue", priority: "high", due_date: tokyoDate(-2), status: "Ready" }},
  {{ id: "child-near3", title: "Child Near3", parent_task_id: "root-overdue", priority: "low", due_date: tokyoDate(2), status: "Ready" }},
  {{ id: "root-far", title: "Root Far", priority: "mid", due_date: tokyoDate(14), status: "Ready" }},
  {{ id: "root-none", title: "Root None", status: "Ready" }},
];

const windowObj = {{
  location: {{ search: "" }},
  requestAnimationFrame: () => 1,
  setTimeout: () => 1,
  addEventListener: () => {{}},
  dispatchEvent: () => {{}},
  PetitUniverse: {{ tasks: () => tasks }},
}};

const documentObj = {{
  readyState: "complete",
  body,
  createElement: makeElement,
  createDocumentFragment: () => ({{ isFragment: true, children: [], appendChild(n) {{ this.children.push(n); return n; }} }}),
  querySelector: (sel) => (sel === "#constellation-grid" ? grid : null),
  addEventListener: () => {{}},
}};

const context = {{
  window: windowObj,
  document: documentObj,
  URLSearchParams,
  CustomEvent: function(name, init) {{ this.type = name; this.detail = init?.detail; }},
  Date,
  Set,
  Map,
  Array,
  String,
  Number,
}};
windowObj.window = windowObj;

vm.runInNewContext(fs.readFileSync({repr(str(hierarchy_path))}, "utf8"), context);
windowObj.PetitUnivWebGLHierarchy.normalize();

const systems = grid.children;
if (systems.length !== 3) throw new Error(`Expected 3 systems, got ${{systems.length}}`);

const p0 = systems[0].children[0];
const c0 = systems[0].children[1].children[0];
const p1 = systems[1].children[0];
const p2 = systems[2].children[0];

const assertEq = (actual, expected, label) => {{
  if (actual !== expected) throw new Error(`${{label}}: expected ${{expected}}, got ${{actual}}`);
}};

assertEq(p0.dataset.dueState, "overdue", "p0 dueState");
assertEq(p0.dataset.priority, "high", "p0 priority");
assertEq(c0.dataset.dueState, "near-3", "c0 dueState");
assertEq(c0.dataset.priority, "low", "c0 priority");
assertEq(p1.dataset.dueState, "far", "p1 dueState");
assertEq(p1.dataset.priority, "mid", "p1 priority");
assertEq(p2.dataset.dueState, undefined, "p2 dueState");
assertEq(p2.dataset.priority, "mid", "p2 priority");
"""
        result = subprocess.run([node_bin, "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, msg=result.stderr or result.stdout)


if __name__ == "__main__":
    unittest.main()

