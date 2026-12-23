import { createHeatClient } from "./client.js";
import { attackDirection } from "./field.js";

const explanation = {
  control: "比较蓝红双方最早到点的时间；颜色在时间差 1.33 秒时饱和。",
  receive: "假设近球球员传出，比较接应者、对手和球到达落点的先后。",
  lane: "估算出脚与传球途中三处被拦截的风险。",
  transition: "按落点到当前球位的距离衰减。",
  threat: "按落点到球门的距离和门角估算。",
  opportunity: "接应 × 线路 × 转移 × 威胁；使用固定对数色阶。",
};
const sideModes = new Set(["receive", "lane", "threat", "opportunity"]);
const fixed = (n, places = 2) => Math.abs(n) < .5 * 10 ** -places ? (0).toFixed(places) : n.toFixed(places);

function reading(surface, point) {
  if (!surface || !point || surface.reason) return "";
  const { model, mode } = surface;
  const value = model.value(mode, point.x, point.y);
  if (!Number.isFinite(value)) return "";
  if (mode === "control") {
    return Math.abs(value) < .005 ? "预计同时到达" :
      `${value > 0 ? "蓝方" : "红方"}预计快 ${fixed(Math.abs(value))} 秒`;
  }
  return `${value > 0 && value < .0005 ? "<0.001" : fixed(value, 3)} 分`;
}

export function mountTacticalView({ field, getScene, makeFlat, pauseReplay }) {
  const $ = id => document.getElementById(id);
  const toggle = $("tactical-toggle"), panel = $("tactical-panel"), mode = $("tactical-mode");
  const side = $("tactical-side"), opacity = $("tactical-opacity"), dimension = $("tactical-dimension");
  const inspect = $("tactical-inspect"), clear = $("tactical-clear"), legend = $("tactical-scale");
  const status = $("tactical-status"), value = $("tactical-value"), method = $("tactical-method");
  const canvas = $("tactical-flat");
  const client = createHeatClient(paint);
  let live, replay, frozen, marker, flat, activeScene, surface;
  let enabled = false, preferFlat = false, inspecting = false;
  let down;

  function setText(el, text) {
    if (el.textContent !== text) el.textContent = text;
  }
  function panelState(snapshot, isFlat, point) {
    const kind = mode.value;
    panel.dataset.mode = kind;
    side.hidden = !sideModes.has(kind);
    if (snapshot && !side.hidden) {
      const direction = attackDirection(snapshot, 1);
      setText(side.options[0], direction > 0 ? "蓝方进攻 →" : "← 蓝方进攻");
      setText(side.options[1], direction < 0 ? "红方进攻 →" : "← 红方进攻");
    }
    dimension.disabled = !getScene()?.setTacticalSurface || getScene().tactical2d || Boolean(frozen);
    dimension.setAttribute("aria-pressed", String(isFlat));
    inspect.setAttribute("aria-pressed", String(inspecting));
    inspect.disabled = !snapshot;
    clear.hidden = !point;
    setText(inspect, inspecting ? "退出查分" : replay?.paused || live?.paused && !replay ? "查分" :
      replay ? "暂停查分" : "定格查分");
    setText(legend.firstElementChild, kind === "control" ? "蓝先到" : "0");
    setText(legend.lastElementChild, kind === "control" ? "红先到" : kind === "opportunity" ? "0.05+" : "1");
    const origin = frozen ? "定格 · 比赛继续" : replay ? "录像" : live?.label || "直播";
    const tick = Number.isFinite(surface?.frame.t) ? `${fixed(surface.frame.t)} 秒` : "";
    const condition = !snapshot ? "等待场上数据" :
      !surface ? client.error ? "热图暂不可用，请重新打开战术视图" : "正在计算热图…" : surface.reason ||
        (point ? `(${fixed(point.x, 1)}, ${fixed(point.y, 1)}) 米` : inspecting ? "点选场内位置" : "");
    setText(status, [origin, (inspecting || replay?.paused) && (surface ? tick : ""), condition].filter(Boolean).join(" · "));
    setText(value, reading(surface, point));
    setText(method, `启发式估算，${kind === "control" ? "不代表实测到达时间" : "不代表真实概率"}。${explanation[kind] || ""}`);
  }
  function clearSurface() {
    activeScene?.setTacticalSurface?.(null);
    activeScene = null;
    surface = null;
  }
  function release() {
    inspecting = false;
    frozen = undefined;
    marker = null;
  }
  function paint() {
    if (!enabled || document.hidden) return;
    const input = frozen || replay || live;
    const snapshot = input?.snapshot;
    const primary = getScene();
    const needsFlat = Boolean(frozen) || preferFlat || !primary?.setTacticalSurface;
    const backedByFlat = Boolean(frozen) || !primary?.tactical2d && needsFlat;
    const showFlat = backedByFlat && Boolean(snapshot);
    canvas.hidden = !showFlat;
    field.classList.toggle("tactical-flat", showFlat);
    const renderer = showFlat ? (flat ||= makeFlat(canvas)) : primary;
    if (renderer !== activeScene) clearSurface();
    activeScene = renderer;
    let next = null;
    if (snapshot) {
      const key = JSON.stringify([snapshot.frame, snapshot.previous]);
      next = client.render(snapshot, Number(side.value), mode.value, { context: input.context, key });
      if ((inspecting || input.paused) && next?.key !== key) next = null;
    } else client.clear();
    surface = next;
    const point = inspecting && surface && !surface.reason ? marker : null;
    renderer?.setTacticalSurface?.(surface, { opacity: opacity.valueAsNumber / 100, point });
    if (showFlat) flat.update(input.map);
    field.classList.toggle("tactical-picking", Boolean(inspecting && surface && !surface.reason));
    panelState(snapshot, needsFlat || Boolean(primary?.tactical2d), point);
  }
  function setEnabled(value) {
    enabled = value;
    toggle.setAttribute("aria-pressed", String(enabled));
    panel.hidden = !enabled;
    if (enabled) paint();
    else {
      client.clear();
      release();
      clearSurface();
      canvas.hidden = true;
      field.classList.remove("tactical-flat", "tactical-picking");
    }
  }
  toggle.addEventListener("click", () => setEnabled(!enabled));
  mode.addEventListener("change", paint);
  side.addEventListener("change", paint);
  opacity.addEventListener("input", paint);
  dimension.addEventListener("click", () => {
    preferFlat = !preferFlat;
    paint();
  });
  inspect.addEventListener("click", () => {
    if (inspecting) release();
    else if (replay) {
      if (!replay.paused) pauseReplay();
      inspecting = true;
    } else if (live) {
      if (!live.paused) frozen = { ...live, context: {} };
      inspecting = true;
    }
    paint();
  });
  clear.addEventListener("click", () => {
    marker = null;
    paint();
    inspect.focus();
  });
  field.addEventListener("pointerdown", event => {
    if (event.isPrimary && event.button === 0) down = [event.clientX, event.clientY];
  }, true);
  field.addEventListener("pointercancel", () => { down = null; }, true);
  field.addEventListener("pointerup", event => {
    if (!event.isPrimary || event.button !== 0 || !down) return;
    const moved = Math.hypot(event.clientX - down[0], event.clientY - down[1]);
    down = null;
    if (!enabled || !inspecting || !surface || surface.reason || moved > 6) return;
    const point = activeScene?.pickTacticalPoint?.(event.clientX, event.clientY);
    const { length, width } = surface.input.field;
    if (!point || Math.abs(point.x) > length / 2 || Math.abs(point.y) > width / 2) return;
    event.stopImmediatePropagation();
    marker = point;
    paint();
  }, true);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      client.clear();
      clearSurface();
    } else paint();
  });
  window.addEventListener("pagehide", () => client.clear());
  window.addEventListener("pageshow", paint);

  return {
    get flat() { return !canvas.hidden; },
    refresh: paint,
    updateLive(input) {
      if (input) toggle.hidden = false;
      if (live?.context !== input?.context || (live?.paused && !input?.paused)) {
        // A local frame stays in place while live play continues, but never across matches.
        if (!replay && (!frozen || live?.context !== input?.context)) release();
      }
      live = input;
      if (!replay && !frozen) paint();
    },
    updateReplay(input, seek = false) {
      if (replay?.context !== input?.context || (replay?.paused && input?.paused === false)) release();
      else if (seek || replay?.snapshot?.frame !== input?.snapshot?.frame) marker = null;
      replay = input;
      paint();
    },
    reset() {
      live = replay = null;
      toggle.hidden = true;
      setEnabled(false);
    },
  };
}
