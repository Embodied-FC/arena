import { paintFieldMarkings } from "../field-markings.js";

const loopback = new Set(["127.0.0.1", "localhost", "[::1]"]);
const labels = {
  press: "主抢", support: "接应", cover: "补防", keeper: "守门", receive: "接球",
  pass: "传球", shoot: "射门", carry: "带球", clear: "解围", through: "直塞", search: "找球", idle: "待命",
  walk: "行走", chase: "追球", shoot_stream: "连续出脚", dribble: "带球", hold: "保持", get_up: "起身",
};
const ballSources = { camera: "本机相机", radio: "队友报球", memory: "短时记忆", unknown: "未知" };
const clockModes = { running: "运行中", paused: "已暂停", stepping: "正在单步" };
const stepUnits = { physics: "物理步", control: "控制周期", decision: "决策", event: "比赛事件" };
const kicks = new Set(["pass", "through", "shoot", "clear"]);
const point = value => Array.isArray(value) && value.length === 2 && value.every(Number.isFinite)
  ? { x: value[0], y: value[1] } : null;
const text = (element, value) => { if (element.textContent !== value) element.textContent = value; };
const label = kind => Object.hasOwn(labels, kind) ? labels[kind] : kind;
const seconds = value => Number.isFinite(value) ? `${value.toFixed(2)} s` : "—";

export function playtestMode(url) {
  return ["http:", "https:"].includes(url.protocol) && loopback.has(url.hostname) &&
    url.pathname.replace(/\/$/, "") === "/watch" && url.searchParams.get("studio") === "1";
}

export function parentOriginAllowed(origin, sameOrigin) {
  return origin === sameOrigin || /^vscode-webview:\/\/[a-z0-9-]+$/i.test(origin) ||
    /^https:\/\/[a-z0-9-]+\.vscode-webview\.net$/i.test(origin);
}

export function readStudioCursor(data) {
  if (data?.mode === "live") return { mode: "live" };
  if (data?.mode === "history" && data.simTime === null && data.generation === undefined)
    return { mode: "history", simTime: null };
  if (data?.mode !== "history" || !Number.isFinite(data.simTime) || data.simTime < 0 ||
      (data.generation !== undefined && (!Number.isSafeInteger(data.generation) || data.generation < 0))) return null;
  return { mode: "history", simTime: data.simTime, generation: data.generation };
}

// A renderer frame and an inspection snapshot arrive through different streams.
// Keep an inspection only while it is current for the match and its own robotId.
export function robotDecision(state, robotId) {
  if (!robotId || !state?.playtest_clock || !Number.isFinite(state.sim_time_s) ||
      !Object.hasOwn(state.inspection || {}, robotId)) return null;
  const { decision, frame } = state.inspection[robotId];
  const observation = frame?.observation;
  const sampled = observation?.robot_id === robotId && observation.generation === state.generation &&
    Number.isFinite(observation.sim_time_s) ? observation.sim_time_s : null;
  const hasFrame = sampled !== null && Math.abs(state.sim_time_s - sampled) <= .5;
  const planTime = decision?.sim_time_s;
  const hasPlan = typeof decision?.intent === "string" && Number.isFinite(planTime) && decision.generation === state.generation &&
    Number.isFinite(decision.sample_time_s) && planTime <= decision.sample_time_s + 1e-6 &&
    planTime <= state.sim_time_s + 1e-3 && state.sim_time_s - planTime <= .6;
  if (!hasFrame && !hasPlan) return null;
  return {
    generation: state.generation,
    simTime: hasPlan ? planTime : sampled,
    intent: hasPlan ? decision.intent : null,
    receiver: hasPlan && typeof decision.receiver === "string" ? decision.receiver : null,
    target: hasPlan ? point(decision.target) : null,
    estimate: hasPlan ? point(decision.estimate) : null,
    ballSource: hasPlan && typeof decision.ball_source === "string" ? decision.ball_source : null,
    requested: hasFrame && typeof frame.requested?.skill === "string" ? frame.requested.skill : null,
    executing: hasFrame && typeof frame.executing?.skill === "string" ? frame.executing.skill : null,
  };
}

export function pickRobot(markers, x, y) {
  let robotId = null, nearest = Infinity;
  for (const [id, { foot, head, label: jersey }] of markers) {
    if (foot.behind || head.behind) continue;
    const dx = head.x - foot.x, dy = head.y - foot.y;
    const fraction = Math.max(0, Math.min(1, ((x - foot.x) * dx + (y - foot.y) * dy) / (dx * dx + dy * dy || 1)));
    const distance = Math.min(
      Math.hypot(x - foot.x - fraction * dx, y - foot.y - fraction * dy),
      jersey && !jersey.behind ? Math.hypot(x - jersey.x, y - jersey.y) : Infinity,
    );
    if (distance <= 15 && distance < nearest) {
      nearest = distance;
      robotId = id;
    }
  }
  return robotId;
}

function circle(ctx, p, radius, color) {
  if (p.behind) return;
  ctx.beginPath();
  ctx.arc(p.x, p.y, radius, 0, 2 * Math.PI);
  ctx.lineWidth = 4;
  ctx.strokeStyle = "#102629";
  ctx.stroke();
  ctx.lineWidth = 2;
  ctx.strokeStyle = color;
  ctx.stroke();
}

function paintTarget(ctx, target, start, color) {
  if (target.behind) return;
  if (start && !start.behind) {
    const dx = target.x - start.x, dy = target.y - start.y, length = Math.hypot(dx, dy);
    if (length >= 12) {
      const x = dx / length, y = dy / length;
      ctx.beginPath();
      ctx.moveTo(start.x, start.y);
      ctx.lineTo(target.x, target.y);
      ctx.lineTo(target.x - 11*x - 5*y, target.y - 11*y + 5*x);
      ctx.moveTo(target.x, target.y);
      ctx.lineTo(target.x - 11*x + 5*y, target.y - 11*y - 5*x);
      ctx.lineWidth = 5;
      ctx.strokeStyle = "#102629";
      ctx.stroke();
      ctx.lineWidth = 2.5;
      ctx.strokeStyle = color;
      ctx.stroke();
    }
  }
  circle(ctx, target, 6, color);
}

export function mountPlaytest({ getHeaders, onFocus, onSelect, onCursor }) {
  const query = new URLSearchParams(location.search);
  const embedded = query.get("embed") === "1" && window.parent !== window;
  document.body.classList.add("playtest-view");
  document.body.classList.toggle("playtest-embedded", embedded);
  document.body.classList.toggle("studio-timeline", Boolean(onCursor));
  const panel = document.getElementById("playtest");
  panel.hidden = false;
  const get = id => panel.querySelector(`#${id}`);
  const roster = get("playtest-player"), follow = get("playtest-follow");
  const decision = get("playtest-decision"), target = get("playtest-target"), skills = get("playtest-skills");
  const clockPanel = get("playtest-clock"), clockStatus = get("playtest-clock-status");
  const feedback = get("playtest-feedback"), clockTicks = get("playtest-ticks");
  const clockToggle = get("playtest-clock-toggle"), unit = get("playtest-step-unit"), step = get("playtest-step");
  const field = document.getElementById("field");
  let state, online, robotId = null, following = false, markers = new Map(), selectionPlan, parentOrigin, announced = false;
  let rosterStamp, queuedRobotId = null, pending = false, clockOverride, recorded = false, historical = false, rerunTimeout;
  const pitch = field.parentElement;
  const readout = pitch.querySelector(".readout");
  const layout = new ResizeObserver(() => {
    pitch.style.setProperty("--playtest-toolbar", `${readout.offsetHeight + panel.offsetHeight + 9}px`);
  });
  layout.observe(panel);
  layout.observe(readout);

  function send(type, detail = {}) {
    if (embedded && parentOrigin) window.parent.postMessage({ source: "efc-arena", type, ...detail }, parentOrigin);
  }
  function finishRerun(message) {
    clearTimeout(rerunTimeout);
    rerunTimeout = null;
    text(feedback, message);
  }
  if (embedded) {
    window.addEventListener("message", event => {
      if (event.source !== window.parent || !parentOriginAllowed(event.origin, location.origin) ||
          (parentOrigin && event.origin !== parentOrigin)) return;
      const data = event.data;
      if (data?.source !== "efc-studio") return;
      if (data.type === "rerun-result" && parentOrigin && rerunTimeout && typeof data.ok === "boolean") {
        finishRerun(data.ok ? "Studio 已确认重跑" : "Studio 未启动重跑");
        return;
      }
      if (data.type === "set-cursor" && onCursor) {
        const cursor = readStudioCursor(data);
        if (!cursor) return;
        parentOrigin = event.origin;
        onCursor(cursor);
        return;
      }
      if (data.type !== "select-player" ||
          !(data.robot_id === null || typeof data.robot_id === "string" && data.robot_id.length)) return;
      parentOrigin = event.origin;
      if (!state) queuedRobotId = data.robot_id;
      else select(data.robot_id);
    });
  }

  const canControl = () => Boolean(state?.playtest_clock && state.inspection && getHeaders().Authorization);
  function refreshClock() {
    const timing = clockOverride || state?.playtest_clock;
    clockPanel.hidden = !canControl();
    if (clockPanel.hidden) return;
    const { mode, sim_time_s: simTime, physics_steps: physics, control_ticks: control,
      decision_ticks: decisions, event_seq: events, step_unit: activeUnit, stop_reason: reason } = timing;
    const matchDone = state.phase === "finished" || reason === "match_finished";
    text(clockStatus, matchDone ? "比赛已结束" : `${historical ? "后台比赛 · " : ""}${clockModes[mode] || "等待时钟"}${
      mode === "stepping" && Object.hasOwn(stepUnits, activeUnit) ? ` · ${stepUnits[activeUnit]}` :
      reason === "event_timeout" ? " · 未等到新事件" : reason === "decision_timeout" ? " · 未等到新决策" : ""}`);
    text(clockTicks, `${seconds(simTime)} · 物理 ${physics} · 控制 ${control} · 决策 ${decisions} · 事件 ${events}`);
    text(clockToggle, mode === "paused" ? "继续" : "暂停");
    clockToggle.disabled = !online || pending || matchDone;
    step.disabled = unit.disabled = !online || pending || matchDone || mode !== "paused";
  }

  async function clockAction(action, stepUnit) {
    if (!canControl() || !online || pending) return;
    pending = true;
    text(feedback, action === "step" ? `等待${stepUnits[stepUnit]}…` : "等待比赛确认…");
    refreshClock();
    const requestHeaders = getHeaders();
    try {
      const response = await fetch("/api/playtest/clock", {
        method: "POST", headers: { ...requestHeaders, "Content-Type": "application/json" },
        body: JSON.stringify(stepUnit ? { action, unit: stepUnit } : { action }),
        signal: AbortSignal.timeout(5000),
      });
      const result = await response.json();
      if (getHeaders() !== requestHeaders) return;
      if (response.ok && Object.hasOwn(clockModes, result.mode)) {
        clockOverride = result;
        text(feedback, "已确认");
      } else {
        text(feedback, result.reason === "match_finished" ? "比赛已结束" : "当前状态无法执行 · 请核对时钟后重试");
      }
    } catch {
      text(feedback, "未收到比赛确认 · 请核对时钟后重试");
    } finally {
      pending = false;
      refreshClock();
    }
  }

  const playerLabel = id => {
    if (!Object.hasOwn(state?.teams || {}, id)) return id;
    const side = state.teams[id] === 1 ? "蓝方" : state.teams[id] === 2 ? "红方" : "球员";
    const number = state.player_numbers?.[id];
    return number == null ? id : `${side} ${number} 号`;
  };

  function refreshDecision() {
    selectionPlan = online && canControl() ? robotDecision(state, robotId) : null;
    const inReplay = recorded || historical;
    const trace = inReplay ? null : selectionPlan;
    const receiver = trace?.receiver && playerLabel(trace.receiver);
    const description = trace?.intent && [label(trace.intent), receiver && `给 ${receiver}`].filter(Boolean).join(" · ");
    text(decision, !robotId ? "点选场上球员查看决策" : inReplay ? "回放中 · 实时决策已隐藏" :
      !online ? "实时信号中断" : !canControl() ? "决策记录仅在本地调试时显示" :
      description || "此球员暂无策略决策记录");
    const location = trace?.target;
    const ballSource = trace?.ballSource;
    text(target, [location && `目标 ${location.x.toFixed(2)} / ${location.y.toFixed(2)} m`,
      ballSource && `球情 ${Object.hasOwn(ballSources, ballSource) ? ballSources[ballSource] : ballSource}`]
      .filter(Boolean).join(" · "));
    text(skills, [trace?.requested && `上次请求 ${label(trace.requested)}`,
      trace?.executing && `执行 ${label(trace.executing)}`].filter(Boolean).join(" · "));
  }

  function select(value, notify = false) {
    if (value !== null && !Object.hasOwn(state?.teams || {}, value)) return;
    const changed = robotId !== value;
    robotId = value;
    following = Boolean(robotId);
    roster.value = robotId ?? "";
    follow.disabled = !robotId;
    follow.setAttribute("aria-pressed", String(following));
    onFocus();
    if (changed) onSelect?.();
    refreshDecision();
    if (notify) send("select-player", { robot_id: robotId });
  }
  function setFollowing(value) {
    following = Boolean(robotId) && value;
    follow.setAttribute("aria-pressed", String(following));
    onFocus();
  }
  roster.addEventListener("change", () => select(roster.value || null, true));
  follow.addEventListener("click", () => setFollowing(!following));
  clockToggle.addEventListener("click", () => {
    void clockAction((clockOverride || state?.playtest_clock)?.mode === "paused" ? "resume" : "pause");
  });
  step.addEventListener("click", () => { if (Object.hasOwn(stepUnits, unit.value)) void clockAction("step", unit.value); });
  let down;
  field.addEventListener("pointerdown", event => {
    if (event.isPrimary && event.button === 0) down = [event.clientX, event.clientY];
  });
  field.addEventListener("pointerup", event => {
    if (!event.isPrimary || event.button !== 0 || !down) return;
    const moved = Math.hypot(event.clientX - down[0], event.clientY - down[1]);
    down = null;
    if (moved > 6 || !online) return;
    const rect = field.getBoundingClientRect();
    const picked = pickRobot(markers, event.clientX - rect.left, event.clientY - rect.top);
    if (picked) select(picked, true);
  });
  field.addEventListener("pointercancel", () => { down = null; });

  return {
    embedded, setFollowing,
    timelineStatus(status) { send("timeline-status", status); },
    setHistorical(value) {
      historical = value;
      markers.clear();
      refreshClock();
      refreshDecision();
    },
    get readyToRerun() { return canControl() && online && Boolean(parentOrigin) && !rerunTimeout; },
    rerunFromFrame(simTime) {
      if (!this.readyToRerun || !Number.isFinite(simTime) || simTime < 0) return;
      text(feedback, "已请求 Studio 从此帧重跑…");
      rerunTimeout = setTimeout(() => finishRerun("等待重跑超时，可重新选择画面再试"), 15000);
      send("rerun-from-frame", { simTime });
    },
    get focus() { return following ? robotId : null; },
    update(data) {
      const first = !state;
      state = data;
      clockOverride = null;
      const stamp = JSON.stringify([data.teams, data.player_numbers]);
      if (stamp !== rosterStamp) {
        rosterStamp = stamp;
        const options = Object.keys(data.teams).map(id => new Option(playerLabel(id), id));
        roster.replaceChildren(new Option("选择球员", ""), ...options);
        if (first && queuedRobotId !== null) select(queuedRobotId);
        else if (robotId && !Object.hasOwn(data.teams, robotId)) select(null);
        else roster.value = robotId || "";
      }
      refreshClock();
      refreshDecision();
    },
    signal(live) {
      if (online === live) return;
      online = live;
      if (embedded && live && !announced) {
        announced = true;
        // A valid snapshot confirms Arena is reachable. Only readiness is sent before the handshake.
        if (parentOrigin) send("ready");
        else window.parent.postMessage({ source: "efc-arena", type: "ready" }, "*");
      }
      refreshClock();
      refreshDecision();
    },
    draw(ctx, { robots, project, time, generation, head, jerseys, replay = false }) {
      if (recorded !== replay) {
        recorded = replay;
        refreshDecision();
      }
      if (historical && !replay) return;
      markers = new Map();
      for (const [id, player] of Object.entries(robots)) {
        markers.set(id, {
          foot: project({ x: player.x, y: player.y, z: .035 }),
          head: project(head?.(id) || player),
          label: jerseys?.get(id),
        });
      }
      const selected = markers.get(robotId);
      if (!selected) return;
      ctx.save();
      circle(ctx, selected.foot, 9, "#dbff96");
      const plan = selectionPlan;
      if (!recorded && plan?.target && plan.generation === generation &&
          Number.isFinite(time) && time >= plan.simTime - .16 && time <= plan.simTime + .6) {
        const kick = kicks.has(plan.intent);
        const color = plan.intent === "shoot" ? "#ffc267" : kick ? "#7ce6ff" : "#dbff96";
        // A kick starts at the strategy's ball estimate, never spectator ground truth.
        const start = kick ? plan.estimate && project(plan.estimate) : selected.foot;
        paintTarget(ctx, project(plan.target), start, color);
      }
      ctx.restore();
    },
  };
}

export function makeFlatScene(canvas, playtest) {
  const ctx = canvas.getContext("2d");
  let state, mode, focus, surface, opacity, marker, ground;
  function draw() {
    if (!state) return;
    const { clientWidth: w, clientHeight: h } = canvas;
    if (!w || !h) return;
    const dpr = Math.min(devicePixelRatio, 2);
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    const { field, robots } = state, half = field.length / 2, wide = field.width / 2;
    const tracked = mode === "follow" ? robots[focus] : null;
    const zoom = tracked ? Math.max(1, Math.min(3, field.length / 8)) : 1;
    const scale = zoom * Math.min(w / (field.length + Math.max(1.4, 2 * (field.goal_depth || 0) + .7)),
      h / (field.width + 1.4));
    ground = { scale, x: tracked?.x ?? 0, y: tracked?.y ?? 0 };
    const project = ({ x, y }) => ({
      x: w / 2 + (x - ground.x) * scale,
      y: h / 2 - (y - ground.y) * scale,
    });
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = "#132c24";
    ctx.fillRect(0, 0, w, h);
    const box = (x, y, dx, dy, fill) => {
      const p = project({ x, y: y + dy });
      if (fill) {
        ctx.fillStyle = fill;
        ctx.fillRect(p.x, p.y, dx * scale, dy * scale);
      } else ctx.strokeRect(p.x, p.y, dx * scale, dy * scale);
    };
    ctx.strokeStyle = "#b9d3b3";
    ctx.lineWidth = 1.35;
    for (let i = 0; i < 10; i++) box(-half + i * field.length / 10, -wide, field.length / 10, field.width,
      i % 2 ? "#335d44" : "#3a654b");
    if (surface?.canvas && !surface.reason && opacity > 0) {
      const top = project({ x: -half, y: wide });
      ctx.save();
      ctx.globalAlpha = opacity;
      ctx.drawImage(surface.canvas, top.x, top.y, field.length * scale, field.width * scale);
      ctx.restore();
    }
    const mid = project({ x: 0, y: 0 });
    ctx.save();
    ctx.translate(mid.x, mid.y);
    ctx.scale(scale, -scale);
    paintFieldMarkings(ctx, field, { color: "#b9d3b3", minLineWidth: 1 / scale });
    ctx.restore();
    for (const side of [-1, 1]) {
      const goalLine = side * half, back = goalLine + side * field.goal_depth;
      box(Math.min(goalLine, back), -field.goal_width / 2, field.goal_depth, field.goal_width);
    }
    for (const [id, robot] of Object.entries(robots)) {
      const p = project(robot);
      const radius = Math.max(6, Math.min(13, .23 * scale));
      ctx.fillStyle = state.teams[id] === 1 ? "#347dd0" : "#bc404e";
      ctx.beginPath();
      ctx.arc(p.x, p.y, radius, 0, 2 * Math.PI);
      ctx.fill();
      ctx.lineWidth = 1.25;
      ctx.strokeStyle = "#edf9f0";
      ctx.stroke();
      ctx.fillStyle = "#fff";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.font = `700 ${Math.round(radius + 1)}px system-ui`;
      ctx.fillText(state.player_numbers[id], p.x, p.y);
    }
    if (state.ball) {
      const p = project({ x: state.ball[0], y: state.ball[1] });
      ctx.fillStyle = "#ffe795";
      ctx.beginPath();
      ctx.arc(p.x, p.y, Math.max(3, state.ball_radius * scale), 0, 2 * Math.PI);
      ctx.fill();
    }
    if (marker) {
      const p = project(marker);
      ctx.beginPath();
      ctx.arc(p.x, p.y, 8, 0, 2 * Math.PI);
      ctx.lineWidth = 4;
      ctx.strokeStyle = "#12251c";
      ctx.stroke();
      ctx.lineWidth = 2;
      ctx.strokeStyle = "#fbffa8";
      ctx.stroke();
    }
    playtest?.draw(ctx, { robots, project, time: state.sim_time_s, generation: state.generation, replay: state.replay });
  }
  const resize = new ResizeObserver(draw);
  resize.observe(canvas);
  return {
    update(value) { state = value; draw(); },
    setCamera(value) { mode = value; draw(); },
    setSpectatorFocus(value) { focus = value; draw(); },
    setTacticalSurface(next, { opacity: alpha = .68, point = null } = {}) {
      surface = next; opacity = alpha; marker = point;
      draw();
    },
    pickTacticalPoint(clientX, clientY) {
      if (!ground) return null;
      const rect = canvas.getBoundingClientRect();
      if (!rect.width || !rect.height) return null;
      return {
        x: ground.x + (clientX - rect.left - rect.width / 2) / ground.scale,
        y: ground.y - (clientY - rect.top - rect.height / 2) / ground.scale,
      };
    },
    tactical2d: true,
    detach() { resize.disconnect(); },
  };
}
