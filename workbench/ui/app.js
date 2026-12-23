import { PlayerScene, drawNumbers, zoomByWheel, zoomFollowWeight } from "./scene.js";
import { castVector, clipGroundToFrustum, drawOcclusions, drawDriveRing, drawShotAim, drawTacticalRadar, drawTargetMarker } from "./radar.js";
import { GamepadInput, dribbleParams, kickTarget, moveHead, walkParams } from "./gamepad.js";
import { MenuPad, keyboardStick } from "./controls.js";
import { preferences, settingsCenter } from "./settings.js";
import { presentation } from "./presentation.js";

const $ = id => document.getElementById(id);
const canvas = $("pitch");
const controls = $("controls");
const ctx = canvas.getContext("2d");
const turf = new Image();
const SHOT_APPROACH_M = 1.2;
const INPUT_STREAM_MS = 65;
const INPUT_WATCHDOG_S = 0.28;
const SCREEN_SHOT_POWER = 0.64;
const DRIBBLE_HOLD_MS = 220;
const DRAG_DEAD_ZONE_PX = 7;
const DRIBBLE_FULL_DRAG_PX = 120;
const POINTER_STOP_S = 1.5;
const CENTERED_STICK = { heading: null, power: 0 };
const DEFAULT_FIELD = { half_length: 1.5, half_width: 1.2, goal_width: 1.2 };
const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
const label = (seat, config = state.config) => {
  const number = config.player_numbers?.[seat];
  if (number == null) return seat;
  return `${config.teams[seat] === 1 ? "蓝" : "红"} ${number} 号`;
};
const phases = { initial: "待入场", ready: "就位", set: "等开球", play: "比赛中", paused: "已暂停", finished: "已结束" };
const reasons = {
  ball_lost: "丢失视野", ball_not_visible: "球不可见", in_kick_range: "已接近球",
  duration_elapsed: "出脚动作结束", chase_timeout: "追球超时", robot_fallen: "机器人倒地",
  watchdog_expired: "指令过期", arrived: "已到达落点", world_pose_unavailable: "定位不可用",
};
const state = {
  config: null, socket: null, status: "idle", seat: null, pilot: null, obs: null,
  caps: {}, seq: 1, order: null, aim: null, dribbleDrag: null, view: null, message: "待入场",
  notice: "连接中", seenAt: 0, releasing: false, marker: null, pointer: null, zoom: 1,
};
const gamepad = { index: null, input: new GamepadInput(), shot: null, driveAt: -Infinity,
  head: null, vectors: null };
const screenPad = {
  index: -1, connected: true, mapping: "standard", axes: [0, 0, 0, 0], buttons: Array(8),
};
const screenControls = $("screen-controls");
const screenStick = $("screen-stick");
const screenShot = $("screen-shot");
const obsGamepad = new URLSearchParams(location.search).get("obs") === "1"
  ? { body: "", sentAt: -Infinity, pending: false } : null;
let scene = new PlayerScene($("studio"), canvas, paint);
const menu = new MenuPad();
let home, game, trials, rooms, subview, roomJoined, advanced = false;
$("lobby").hidden = true;

async function loadQuickGame() {
  const [{ createHome }, { matchday }, { createTrials }, { createAcademy }, { createClub }, { createRoomsHub }] =
    await Promise.all([import('./home.js'), import('./matchday.js'), import('./trials.js'),
      import('./academy.js'), import('./club.js'), import('./rooms.js')]);
  if (home) return;
  const club = createClub();
  const field = document.querySelector('.field');
  const fieldFocus = () => canvas.focus();
  const join = trial => new Promise((resolve, reject) => {
    if (state.status !== 'idle') return reject(Error('正在连接比赛，请稍候。'));
    connect({ seat: state.config.quick_game.seat, resolve, reject, trial });
  });
  const back = () => { subview = null; paint(); };
  const academy = createAcademy(document.body, { exit: () => { academy.show(false); back(); } });
  rooms = createRoomsHub(document.body, {
    onBack: back,
    defaultDuration: () => state.config?.quick_game?.duration_s,
    getClub() {
      const { teamName: name, badge: crest, primaryColor: primary, secondaryColor: secondary } = club.profile();
      return { name, crest, primary, secondary };
    },
    importClub: card => club.applyProfile({ teamName: card.name, badge: card.crest,
      primaryColor: card.primary, secondaryColor: card.secondary }),
  });
  function open(page) {
    subview = page;
    paint();
    if (page === 'academy') academy.show(true);
    else rooms.show(page);
  }
  trials = createTrials(field, { join, fieldFocus,
    start: payload => gameRequest('trial', payload),
    async exit({ generation }) {
      if (generation != null) await gameRequest('trial/exit', { generation });
      $('release').click();
    },
  });
  const graphics = Object.create(preferences);
  // Pass the current settings to previews without saving club data in graphics preferences.
  const sync = () => Object.assign(graphics, preferences, { clubKit: club.profile() });
  sync();
  home = createHome({ preferences: graphics, openAdvanced() { advanced = true; paint(); },
    startQuick: () => join(), openClub: () => club.open(), openTrials: () => trials.open(state.config.trials, state.config.field),
    openAcademy: () => open('academy'), openRooms: () => open('rooms'), openCommunity: () => open('community'),
    openCustomMatch() { open('rooms'); rooms.createMatch(); },
  });
  const refresh = () => { sync(); home.club(graphics.clubKit); home.configure(); };
  club.onChange(refresh);
  refresh();
  quickGraphics = graphics;
  syncGraphics = sync;
  $('lobby-home').onclick = () => { advanced = false; paint(); };
  game = matchday(field, { settings: graphics, club, fieldFocus,
    exit: () => { advanced = false; $('release').click(); },
    play: ({ generation }) => gameRequest('play', { generation }),
  });
}
let quickGraphics, syncGraphics;
async function gameRequest(route, payload) {
  const token = state.renderToken;
  if (route !== "trial/exit" && token && scene.detail && !sceneReady() && !state.releasing) void mountScene(token);
  const deadline = performance.now() + 12000;
  while (route !== "trial/exit" && token && token === state.renderToken && !state.releasing && !sceneReady() && performance.now() < deadline)
    await new Promise(resolve => setTimeout(resolve, 80));
  if (!token || token !== state.renderToken || state.releasing || (route !== "trial/exit" && !sceneReady())) throw Error("球场尚未就绪，请重试。");
  const response = await fetch(`/api/game/${route}`, { method: "POST", signal: AbortSignal.timeout(10000),
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
    body: JSON.stringify(payload) });
  if (!response.ok) throw Error("开球失败，请重试或返回主菜单。");
  return (await response.json()).state;
}
const field = document.querySelector(".field");
const effects = presentation(field);
const kickoffBlackout = document.createElement("div");
kickoffBlackout.className = "kickoff-blackout";
kickoffBlackout.setAttribute("aria-hidden", "true");
field.append(kickoffBlackout);
let kickoffFade;
const radar = $("radar");
const radarCtx = radar.getContext("2d");
const use3D = () => Boolean(state.config?.player_3d);
const sceneReady = () => scene.status === "ready" && performance.now() - scene.frameAt < 1300;
const canAct = () => state.status === "live" && !game?.blocking && !trials?.blocking && !state.releasing && state.obs?.match.can_act &&
  !state.obs.self.fallen && performance.now() - state.seenAt < 900;
const knows = skill => Boolean(state.caps.skills?.[skill]);
const keyboard = keyboardStick(() => canAct() && !document.querySelector("dialog[open]") &&
  (!use3D() || sceneReady()));
const three = () => state.config?.player_3d?.kind === "three";

async function mountScene(token) {
  if (!use3D()) return;
  state.renderToken = token;
  if (three()) {
    try {
      const { Arena } = await import("./arena.js");
      if (token !== state.renderToken || state.releasing) return;
      if (!(scene instanceof Arena)) scene = new Arena($("studio"), canvas, paint, quickGraphics ?? preferences);
      setZoom(1);
      $("camera").value = preferences.camera;
      return scene.attach(token, state.seat, state.config.player_3d);
    } catch {
      scene.detail = "球场资源未加载";
      paint();
      return;
    }
  }
  scene.attach(`/render/player/${encodeURIComponent(token)}/`, state.seat,
    state.config.player_3d.distance, state.config.field);
}

function announceReady() {
  const token = state.renderToken;
  if (state.readyToken === token || !token) return;
  state.readyToken = token;
  void fetch("/api/player-ready", { method: "POST", headers: { Authorization: `Bearer ${token}` } })
    .then(response => { if (!response.ok) throw Error(response.status); })
    .catch(() => {
      setTimeout(() => { if (state.readyToken === token) state.readyToken = null; }, 800);
    });
}

const selectedSeat = () => $("seat").querySelector(":checked")?.value;
function showSeats(config) {
  const selected = selectedSeat();
  const current = config.seats.find(s => s.seat === (config.quick_game?.seat ?? selected)) ||
    config.seats.find(s => !s.active_pilot) || config.seats[0];
  const previous = state.config?.seats.find(s => s.seat === selected);
  if (current?.seat !== selected || previous?.active_pilot !== current?.active_pilot ||
      previous?.autopilot !== current?.autopilot) {
    $("force").checked = false;
  }
  const rows = new Map();
  for (const seat of config.seats) {
    const side = config.teams[seat.seat];
    if (!rows.has(side)) {
      const row = document.createElement("div");
      row.className = side === 1 ? "blue" : "red";
      const name = document.createElement("strong");
      name.textContent = side === 1 ? "蓝方" : "红方";
      row.append(name);
      rows.set(side, row);
    }
    const item = document.createElement("label");
    const radio = document.createElement("input");
    radio.type = "radio";
    radio.name = "seat";
    radio.value = seat.seat;
    radio.disabled = Boolean(config.quick_game && config.quick_game.seat !== seat.seat);
    radio.checked = seat === current;
    item.title = `${label(seat.seat, config)} · ${seatStatus(seat)}`;
    radio.setAttribute("aria-label", item.title);
    item.dataset.busy = String(Boolean(seat.active_pilot));
    if (seat.autopilot) item.dataset.ai = "AI";
    const number = document.createElement("span");
    number.textContent = config.player_numbers?.[seat.seat] ?? rows.get(side).children.length;
    item.append(radio, number);
    rows.get(side).append(item);
  }
  const columns = Math.min(5, Math.max(1, ...Array.from(rows.values(), row => row.children.length - 1)));
  $("seat").style.setProperty("--columns", columns);
  $("seat").replaceChildren(...rows.values());
}

const seatStatus = seat => seat.autopilot ? "AI 托管" : seat.active_pilot ? "已占用" : "空闲";

function updateHUD() {
  const live = state.status === "live";
  const match = state.obs?.match;
  const atHome = Boolean(home && !subview && !advanced && !live);
  home?.show(atHome);
  $("lobby-home").hidden = !home && !state.config?.room;
  $("lobby").hidden = live || atHome || Boolean(subview) || (!state.config && state.notice === "连接中");
  $("match-header").hidden = $("match-player").hidden = !live;
  $("lobby-notice").textContent = state.notice === "等待入场" ? "" : state.notice;
  $("connection").textContent = state.notice;
  $("connection").dataset.live = live;
  if (!live) {
    const selected = selectedSeat();
    const chosen = state.config?.seats.find(s => s.seat === selected);
    $("seat").disabled = state.status !== "idle" || !state.config;
    $("selection").textContent = chosen ? `${label(selected)} · ${seatStatus(chosen)}` : "";
    $("takeover").hidden = Boolean(state.config?.room) || !chosen?.active_pilot;
    $("force").disabled = state.status !== "idle";
    $("claim").disabled = $("seat").disabled || !chosen || (chosen.active_pilot && (state.config.room ? !chosen.autopilot : !$("force").checked));
    $("claim").querySelector("span").textContent = state.status === "joining" ? "正在入场…" : "进入比赛";
  }
  $("release").hidden = !live;
  $("release").disabled = !live || state.releasing;
  $("chase").disabled = !canAct() || !knows("chase") || !inputBall();
  screenShot.disabled = !canAct() || !knows("shoot_stream") || !inputBall();
  if (screenShot.disabled) screenPad.buttons[7] = undefined;
  $("stop").disabled = !live || state.releasing || !knows("hold");
  $("recover").disabled = !live || state.releasing || !state.obs?.self.fallen || !knows("get_up");
  $("phase").textContent = match ? phases[match.paused && match.phase === "play" ? "paused" : match.phase] || match.phase : "未入场";
  $("sight").textContent = state.obs && (!use3D() || sceneReady()) ?
    (inputBall() ? "球可见" : "球不在视野内") : "本席视角";
  $("order").textContent = state.message;
  $("blue").textContent = match?.score[0] ?? "–";
  $("red").textContent = match?.score[1] ?? "–";
  const seconds = Math.floor(match?.clock_s ?? 0);
  $("clock").textContent = match ? `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}` : "--:--";
}

async function refreshConfig() {
  try {
    const response = await fetch("/api/config", { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const config = await response.json();
    const teams = Object.values(config.teams);
    const roster = `${teams.filter(t => t === 1).length} VS ${teams.filter(t => t === 2).length}`;
    $("lobby-teams").textContent = roster;
    $("lobby-phase").textContent = phases[config.match_phase] || "";
    const previousSeats = state.config?.seats;
    if (!previousSeats || config.seats.length !== previousSeats.length ||
        config.seats.some((s, i) => s.seat !== previousSeats[i].seat ||
          s.active_pilot !== previousSeats[i].active_pilot ||
          s.autopilot !== previousSeats[i].autopilot ||
          config.teams[s.seat] !== state.config.teams[s.seat] ||
          config.player_numbers?.[s.seat] !== state.config.player_numbers?.[s.seat])) {
      showSeats(config);
    }
    if (config.quick_game && !home) await loadQuickGame();
    state.config = config;
    if (config.room && !roomJoined) {
      roomJoined = true;
      const hub = new URL(config.room.hub_url);
      if (hub.protocol === 'http:' && hub.hostname === '127.0.0.1') $('lobby-home').onclick = () => location.assign(hub);
      const seat = new URLSearchParams(location.search).get('seat');
      if (config.seats.some(s => s.seat === seat)) connect({ seat });
    }
    home?.update(config);
    settings.setRenderer(three(), use3D());
    $("full").hidden = !document.fullscreenEnabled;
    $("follow").hidden = !use3D() || three() || !config.field;
    $("camera").hidden = !three();
    if (config.watch_url) {
      $("watch").href = $("lobby-watch").href = config.watch_url;
    }
    $("watch").hidden = $("lobby-watch").hidden = $("referee-desk").hidden =
      $("lobby-referee").hidden = !config.watch_url;
    if (["连接中", "工作台未连接"].includes(state.notice)) state.notice = "等待入场";
    $("lobby-signal").dataset.online = "true";
    $("lobby-signal").lastElementChild.textContent = "工作台在线";
  } catch {
    if (!state.config) state.notice = "工作台未连接";
    $("lobby-signal").dataset.online = "false";
    $("lobby-signal").lastElementChild.textContent = "连接中断";
  }
  paint();
}

function send(message) {
  if (state.socket?.readyState !== WebSocket.OPEN) return false;
  state.socket.send(JSON.stringify(message));
  return true;
}

function command(skill, params = {}, timeout_s) {
  if (state.status !== "live" || state.releasing || !knows(skill)) return null;
  const seq = state.seq++;
  return send({ type: "command", id: seq, command: { skill, params, seq, timeout_s } }) ? seq : null;
}

function connect(quick) {
  if (state.status !== "idle" || !state.config) return;
  const seat = quick?.seat ?? selectedSeat();
  const force = !quick && !$("takeover").hidden && $("force").checked;
  state.status = "joining";
  state.notice = "正在入场…";
  state.pilot = `human:web:${crypto.randomUUID()}`;
  const socket = new WebSocket(state.config.ws_url);
  state.socket = socket;
  const timeout = setTimeout(() => { if (state.status === "joining") socket.close(); }, 10000);
  socket.onopen = () => send({ type: "claim", seat, pilot_id: state.pilot, kind: "human", force });
  socket.onmessage = ({ data }) => {
    if (socket !== state.socket) return;
    const msg = JSON.parse(data);
    if (msg.type === "hello") {
      clearTimeout(timeout);
      effects.reset();
      state.status = "live";
      state.seat = msg.seat;
      state.caps = msg.capabilities;
      state.notice = `在场 · ${label(msg.seat)}`;
      state.message = "待命";
      if (quick?.trial) trials.connect(quick.trial);
      else game?.connect(state.config, msg.seat);
      mountScene(msg.token);
      if (msg.observation) observe(msg.observation);
      quick?.resolve?.();
    } else if (msg.type === "observation" && !state.releasing) {
      observe(msg.data);
    } else if (msg.type === "receipt") {
      receiveReceipt(msg.data);
    } else if (msg.type === "result" && msg.data.released) {
      state.notice = "已离场";
      socket.close();
    } else if (msg.type === "error") {
      const code = msg.error.code;
      if (state.status === "joining" || ["unauthorized", "not_authority"].includes(code)) {
        state.notice = code === "seat_controlled" ? "席位已被占用" :
          ["unauthorized", "not_authority"].includes(code) ? "席位控制权已变更" : `入场失败 · ${code}`;
        socket.close();
      } else if (msg.id === state.order?.seq) {
        stop(`指令未接收 · ${code}`);
      }
    }
    // Arena refreshes the HUD on its draw frame. Keep generation gating in sync
    // even while waiting for the first frame after a restart.
    if (three() && sceneReady() && msg.type === "observation") scene.layout(state.obs.generation, state.zoom);
    else paint();
  };
  socket.onclose = () => {
    clearTimeout(timeout);
    if (socket !== state.socket) return;
    effects.reset();
    kickoffFade?.cancel();
    resetGamepad();
    clearDribbleDrag();
    if (state.status === "joining" && state.notice === "正在入场…") state.notice = "无法连接到比赛";
    if (state.notice.startsWith("在场")) state.notice = "已断开";
    quick?.reject?.(Error(state.notice));
    game?.reset();
    trials?.reset();
    scene.detach();
    Object.assign(state, {
      socket: null, status: "idle", seat: null, obs: null, caps: {},
      order: null, aim: null, marker: null, message: "待入场", releasing: false, renderToken: null,
    });
    $("force").checked = false;
    void refreshConfig();
    paint();
  };
  paint();
}

function observe(obs) {
  const previous = state.obs;
  state.obs = obs;
  const match = obs.match;
  if (previous && !trials?.active && !preferences.reduced &&
      (state.config.quick_game || state.config.room) && obs.generation > previous.generation &&
      match.phase === "play" && match.set_play === "kickoff" &&
      match.score.some((score, team) => score > previous.match.score[team])) {
    kickoffFade?.cancel();
    kickoffFade = kickoffBlackout.animate(
      [{ opacity: 1 }, { opacity: 1, offset: .22 }, { opacity: 0 }],
      { duration: 550, easing: "ease-out" },
    );
  }
  effects.match(match, obs);
  if (trials?.active) trials.observe(obs);
  else game?.observe(obs);
  if (obs.match.phase !== "finished") $("result").hidden = true;
  if (previous?.sim_time_s !== obs.sim_time_s) state.seenAt = performance.now();
  if (previous && (previous.generation !== obs.generation || !obs.match.can_act || obs.self.fallen)) {
    resetGamepad();
    clearDribbleDrag();
    if (["move", "chase", "shoot", "dribble", "drive"].includes(state.order?.kind)) {
      stop(obs.self.fallen ? "倒地 · 等待恢复" : "比赛状态变更 · 指令取消");
    }
    state.aim = null;
  }
  if (!ballWorld()) state.aim = null;
}

function stop(message = "已下达停步") {
  clearDribbleDrag();
  state.aim = null;
  state.marker = null;
  state.order = { kind: "stop", skill: "hold", seq: command("hold") };
  state.message = message;
}

function ballWorld() {
  const obs = state.obs;
  if (!obs?.ball.visible || obs.self.x === null) return null;
  const { x, y, yaw } = obs.self;
  const c = Math.cos(yaw), s = Math.sin(yaw);
  return { x: x + c * obs.ball.x - s * obs.ball.y, y: y + s * obs.ball.x + c * obs.ball.y };
}

function inputBall() {
  if (!use3D()) return ballWorld();
  return sceneReady() && ballWorld() ? scene.frame.ball : null;
}

function chase(shot = null, source = null) {
  if (!canAct() || !ballWorld()) return null;
  if (shot && Math.hypot(state.obs.ball.x, state.obs.ball.y) <= SHOT_APPROACH_M) {
    return shoot(shot, source);
  }
  // Chase's configurable stop radius tops out at 1 m. SHOOT owns the final approach.
  const seq = command("chase", shot ? { kick_range_m: 1.0 } : {});
  if (seq === null) return null;
  state.order = { kind: "chase", skill: "chase", seq, shot, source };
  state.message = shot ? "迎球准备出脚" : "追球";
  return seq;
}

function shoot(shot, source = null) {
  if (!canAct() || !ballWorld()) {
    stop("球不可见 · 未出脚");
    return null;
  }
  const seq = command("shoot", { heading_world: shot.heading, speed: shot.speed, duration_s: 3.0 });
  if (seq === null) return null;
  state.order = { kind: "shoot", skill: "shoot", seq, source };
  state.message = `${shot.label || "出脚"} · 目标 ${shot.speed.toFixed(1)} m/s`;
  return seq;
}

function receiveReceipt(receipt) {
  const order = state.order;
  if (!order || order.seq !== receipt.seq || order.skill !== receipt.skill) return;
  if (receipt.phase === "running" && order.kind === "stop") {
    state.order = null;
    return;
  }
  if (!["succeeded", "failed", "rejected", "preempted", "expired"].includes(receipt.phase)) return;
  if (order.shot && receipt.phase === "succeeded" && receipt.reason === "in_kick_range") {
    shoot(order.shot, order.source);
    return;
  }
  state.message = order.kind === "dribble" && order.source === "pointer" && order.stop &&
    !state.dribbleDrag && receipt.phase === "expired" ? "待命" :
    reasons[receipt.reason] || (receipt.reason ? `指令结束 · ${receipt.reason}` : "指令结束");
  state.order = null;
}

function moveTo(point) {
  if (!canAct() || !knows("chase") || state.obs.self.x === null) return;
  if (!inField(point)) {
    state.message = "请选择场内落点";
    return;
  }
  const seq = command("chase", { target_x: point.x, target_y: point.y });
  if (seq === null) return;
  state.order = { kind: "move", skill: "chase", seq };
  state.marker = { ...point, kind: "move", time: performance.now() };
  state.message = "跑向落点";
}

function projection(w, h) {
  const field = state.config?.field || DEFAULT_FIELD;
  const { half_length: l, half_width: b, goal_width: g } = field;
  const scale = Math.max(1, Math.min((w - 42) / (2 * l * 1.10), (h - 80) / (2 * b))) * state.zoom;
  const self = state.obs?.self, pan = scale * zoomFollowWeight(state.zoom);
  return { w, h, l, b, g, scale, x0: w / 2 - (self?.x ?? 0) * pan, y0: h / 2 + (self?.y ?? 0) * pan };
}

function screen(p) {
  if (use3D()) return scene.project(p);
  const v = state.view;
  return { x: v.x0 + p.x * v.scale, y: v.y0 - p.y * v.scale };
}

function world(event, z = 0) {
  const v = state.view, box = canvas.getBoundingClientRect();
  if (use3D()) return scene.resizing ? null : scene.unproject(event.clientX - box.left, event.clientY - box.top, z);
  return { x: (event.clientX - box.left - v.x0) / v.scale, y: (v.y0 - event.clientY + box.top) / v.scale };
}

function inField(p) {
  return p && Math.abs(p.x) <= state.view.l && Math.abs(p.y) <= state.view.b;
}

function hitBall(event, ball) {
  const p = screen(ball), box = canvas.getBoundingClientRect();
  if (!p || p.behind) return false;
  const edge = screen({ ...ball, x: ball.x + 0.33 });
  const radius = clamp(Math.abs(edge.x - p.x), event.pointerType === "touch" ? 24 : 15, 30);
  return Math.hypot(event.clientX - box.left - p.x, event.clientY - box.top - p.y) <=
    radius;
}

const castRadius = () => state.view.l <= 4 ? Math.max(0.42, state.view.l * 0.42) :
  clamp(2 * state.view.l * 0.145, 2, 3.15);
const project = (x, y, z) => { const p = screen({ x, y, z }); return [p.x, p.y]; };

function aimShot(origin, end = state.aim.end) {
  if (!origin) return null;
  // Project both ends in the same camera frame so a pan does not add drag.
  const from = world(state.aim.start, origin.z);
  const to = world(end, origin.z);
  if (!from || !to) return null;
  const cursor = { x: origin.x + (to.x - from.x), y: origin.y + (to.y - from.y) };
  const cast = castVector(origin, cursor, castRadius());
  const speed = cast.power * 9;
  return { ...cast, origin, cursor, heading: cast.angle, speed: cast.power > 0.012 ? Math.max(1, speed) : speed };
}

function circle(x, y, r, fill, stroke) {
  ctx.beginPath();
  ctx.arc(x, y, r, 0, Math.PI * 2);
  if (fill) { ctx.fillStyle = fill; ctx.fill(); }
  if (stroke) { ctx.strokeStyle = stroke; ctx.stroke(); }
}

function paint() {
  updateHUD();
  if (state.status !== "live") return;
  if (use3D()) scene.layout(state.obs?.generation, state.zoom, preferences.resolutionScale / 100);
  const w = canvas.clientWidth, h = canvas.clientHeight, dpr = Math.min(devicePixelRatio || 1, 2);
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const v = state.view = projection(w, h);
  const ready = sceneReady();
  const renderedBall = inputBall();
  canvas.style.cursor = state.aim || state.dribbleDrag?.started ? "grabbing" : "crosshair";
  $("scene-status").hidden = !use3D() || ready;
  $("scene-detail").textContent = state.status === "live" ?
    (scene.detail || "正在同步 3D 球场…") : "选择席位入场";
  $("scene-retry").hidden = !scene.detail || state.status !== "live" || state.releasing;
  $("minimap").hidden = !use3D() || !ready || !preferences.radar;
  if (use3D()) {
    if (!renderedBall) state.aim = null;
    if (ready) {
      drawSceneOverlay();
      if (preferences.radar) drawRadar();
      if (three()) {
        effects.touch(scene.frame.touches);
        const result = $("result");
        result.hidden = game?.active || trials?.active || state.obs?.match.phase !== "finished";
        if (!result.hidden) {
          const summary = `终场　${state.obs.match.score.join(" : ")}　·　${label(state.seat)}触球 ${scene.frame.touches} 次`;
          if (result.textContent !== summary) result.textContent = summary;
        }
      }
      announceReady();
    }
    drawAim();
    return;
  }
  const { scale: s, l, b, g, x0, y0 } = v;
  const left = x0 - l * s, top = y0 - b * s, width = 2 * l * s, height = 2 * b * s;
  ctx.fillStyle = "#254c36";
  ctx.fillRect(left - 8, top - 8, width + 16, height + 16);
  if (turf.complete && turf.naturalWidth) {
    ctx.globalAlpha = 0.25;
    ctx.drawImage(turf, left - 8, top - 8, width + 16, height + 16);
    ctx.globalAlpha = 1;
  }
  ctx.fillStyle = "#b8e6ad14";
  for (let i = 0; i < 10; i += 2) ctx.fillRect(left + i * width / 10, top, width / 10, height);
  ctx.lineWidth = 1.5;
  ctx.strokeStyle = "#c6dcccaa";
  ctx.strokeRect(left, top, width, height);
  ctx.beginPath(); ctx.moveTo(x0, top); ctx.lineTo(x0, top + height); ctx.stroke();
  const field = state.config.field || DEFAULT_FIELD;
  circle(x0, y0, (field.circle_radius ?? l*.17) * s, null, "#c6dccca0");
  circle(x0, y0, 2, "#c6dccc");
  for (const sign of [-1, 1]) {
    const goal = x0 + sign * l * s;
    ctx.strokeStyle = sign < 0 ? "#8fc4ff" : "#ffa6a1";
    ctx.strokeRect(goal, y0 - g * s / 2, sign * (field.goal_depth ?? l*.07) * s, g * s);
    ctx.strokeStyle = "#c6dccc85";
    for (const area of ["penalty_area", "goal_area"]) {
      if (area === "goal_area" && !field.goal_area_width) continue;
      const span = (field[`${area}_width`] ?? b*1.14) * s;
      ctx.strokeRect(goal, y0 - span/2, -sign * (field[`${area}_length`] ?? l*.23) * s, span);
    }
    if (field.penalty_arc_radius) {
      const a = Math.acos((field.penalty_area_length-field.penalty_dist)/field.penalty_arc_radius);
      ctx.save(); ctx.translate(goal, y0); ctx.scale(sign, 1);
      circle(-field.penalty_dist*s, 0, 2, "#c6dccc");
      ctx.beginPath();
      ctx.arc(-field.penalty_dist*s, 0, field.penalty_arc_radius*s, Math.PI-a, Math.PI+a);
      ctx.stroke();
      for (const side of [-1, 1]) {
        ctx.beginPath();
        ctx.arc(0, side*b*s, field.corner_arc_radius*s, Math.PI, Math.PI+side*Math.PI/2, side<0);
        ctx.stroke();
      }
      ctx.restore();
    }
  }
  drawTarget();
  const obs = state.obs;
  if (obs) {
    for (const p of obs.players) if (p.visible) drawPlayer(p, p.team_id, false);
    if (obs.self.x !== null) drawPlayer({ ...obs.self, seat: obs.seat }, state.config.teams[obs.seat], true);
    const ball = ballWorld();
    if (ball) {
      const p = screen(ball);
      if (state.order?.kind === "chase") circle(p.x, p.y, 14, null, "#e5f492");
      circle(p.x, p.y, clamp(s * 0.11, 5, 10), "#f7fbf0", "#101e16");
      circle(p.x, p.y, 2, "#26342a");
    }
  }
  drawAim();
}

function drawTarget() {
  if (!state.marker) return;
  const scale = clamp(state.view.l / 5, 0.44, 1);
  if (!drawTargetMarker(ctx, project, state.marker, performance.now(), scale)) state.marker = null;
}

function drawSceneOverlay() {
  const isThree = three();
  if (isThree) {
    scene.labels(ctx);
    if (scene.mode === "eye") return;
  }
  if (!isThree || preferences.cone) {
    const { l, b } = state.view;
    const outer = [[-l, -b], [l, -b], [l, b], [-l, b]];
    ctx.beginPath();
    for (const ground of [outer, scene.frame.ground_polygon]) {
      if (!ground || ground.length < 3) continue;
      const polygon = isThree ? clipGroundToFrustum(ground, scene.frustum.planes) : ground;
      if (polygon.length < 3) continue;
      polygon.forEach(([x, y], i) => {
        const p = screen({ x, y });
        ctx[i ? "lineTo" : "moveTo"](p.x, p.y);
      });
      ctx.closePath();
    }
    ctx.fillStyle = "#091c234e";
    ctx.fill("evenodd");
    if (isThree) drawOcclusions(ctx, scene.frame.ground_polygon, scene.frame.shadows, project, scene.frustum.planes);
  }
  if (!isThree && preferences.numbers) drawNumbers(ctx, scene.mapping, scene.frame.robots, state.seat);
  const vectors = driveVectors();
  drawDriveRing(ctx, project, scene.frame.robots[state.seat], vectors ? 0.48 : 0.28, vectors);
  const ball = inputBall();
  if (ball && (state.order?.kind === "chase" || (!state.aim && state.pointer && hitBall(state.pointer, ball)))) {
    ctx.beginPath();
    for (let i = 0; i <= 32; i++) {
      const a = i * Math.PI / 16;
      const [x, y] = project(ball.x + 0.32 * Math.cos(a), ball.y + 0.32 * Math.sin(a));
      ctx[i ? "lineTo" : "moveTo"](x, y);
    }
    ctx.strokeStyle = "#e9ff8e";
    ctx.lineWidth = 1.6;
    ctx.stroke();
  }
  drawTarget();
}

function drawRadar() {
  const w = radar.clientWidth, h = radar.clientHeight, dpr = Math.min(devicePixelRatio || 1, 2);
  if (radar.width !== Math.round(w * dpr) || radar.height !== Math.round(h * dpr)) {
    radar.width = Math.round(w * dpr);
    radar.height = Math.round(h * dpr);
    radarCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  const { l, b } = state.view;
  drawTacticalRadar(radarCtx, w, h, { ...state.config.field, length: 2*l, width: 2*b }, {
    self: scene.frame.robots[state.seat], players: Object.values(scene.frame.robots),
    ball: inputBall(), camera: { ground_polygon: scene.frame.ground_polygon }, shadows: scene.frame.shadows,
  });
}

function drawAim() {
  const shot = gamepad.shot, ball = (state.aim || shot) && inputBall();
  const aim = state.aim ? aimShot(ball) : ball && shot;
  $("aim").hidden = !aim;
  $("shot-state").classList.toggle("active", Boolean(aim) || state.order?.kind === "shoot" || Boolean(state.order?.shot));
  if (!aim) return;
  // In first person, a ground-space aim ring can cross behind the lens.
  if (three() && scene.mode === "eye") {
    const angle = (state.aim ? aim.angle : shot.heading) - scene.heading;
    const x = canvas.clientWidth / 2, y = canvas.clientHeight * .72;
    ctx.save();
    ctx.translate(x, y);
    ctx.rotate(-angle);
    ctx.beginPath();
    ctx.moveTo(0, 0); ctx.lineTo(54, 0); ctx.lineTo(42, -7);
    ctx.moveTo(54, 0); ctx.lineTo(42, 7);
    ctx.strokeStyle = "#dcff96"; ctx.lineWidth = 4; ctx.stroke();
    ctx.restore();
  }
  else if (state.aim) drawShotAim(ctx, project, aim, castRadius());
  else {
    const length = castRadius() * Math.max(0.12, shot.power);
    drawShotAim(ctx, project, { origin: ball, cursor: {
      x: ball.x + Math.cos(shot.heading) * length, y: ball.y + Math.sin(shot.heading) * length,
    } }, castRadius());
  }
  $("power-fill").style.width = `${aim.power * 100}%`;
  $("power").textContent = `${Math.round(aim.power * 100)}%`;
  $("speed").textContent = `${aim.speed.toFixed(1)} m/s`;
}

function drawPlayer(player, team, own) {
  const p = screen(player);
  const r = clamp(state.view.scale * 0.16, 10, 17);
  const color = team === 1 ? "#8fc4ff" : "#ffa6a1";
  if (own) circle(p.x, p.y, r + 5, "#e5f49235", "#e5f492");
  circle(p.x, p.y, r, player.fallen ? "#5b645b" : color, "#0d1914");
  ctx.fillStyle = color;
  ctx.save();
  ctx.translate(p.x, p.y);
  ctx.rotate(-player.yaw);
  ctx.beginPath(); ctx.moveTo(r + 6, 0); ctx.lineTo(r - 1, -4); ctx.lineTo(r - 1, 4); ctx.fill();
  ctx.restore();
  const vectors = driveVectors();
  if (own && vectors) drawDriveRing(ctx, project, player, (r + 9) / state.view.scale, vectors);
  ctx.fillStyle = "#131b18";
  ctx.font = "bold 12px monospace"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
  if (preferences.numbers) ctx.fillText(player.seat.split("_").at(-1), p.x, p.y + 1);
}

function resetGamepad(preserveKeys = false) {
  $("input-meter").hidden = true;
  if (!preserveKeys) keyboard.clear();
  resetScreenPad();
  gamepad.input.reset();
  gamepad.driveAt = -Infinity;
  gamepad.shot = null;
  gamepad.head = null;
  gamepad.vectors = null;
}

function yieldGamepad() {
  if (state.order?.source === "gamepad" && ["shoot_stream", "dribble"].includes(state.order.skill)) stop();
  gamepad.input.interrupt();
  gamepad.shot = null;
  gamepad.head = null;
  gamepad.vectors = null;
}

function activeDribble(source) {
  const order = state.order;
  return order?.kind === "dribble" && order.source === source ? order : null;
}

function driveVectors() {
  return state.order?.kind === "dribble" ? state.order.vectors : gamepad.vectors;
}

function streamDribble(stick, source, now, released = false) {
  const params = dribbleParams(stick, state.obs.self.yaw);
  const active = activeDribble(source);
  if (!released && active && active.stop === params.stop && now - active.sentAt < INPUT_STREAM_MS) return false;
  const seq = command("dribble", params, released ? POINTER_STOP_S : INPUT_WATCHDOG_S);
  if (seq === null) return false;
  gamepad.vectors = null;
  state.marker = null;
  state.order = { kind: "dribble", skill: "dribble", seq, source, stop: params.stop, sentAt: now,
    vectors: params.stop ? null : { left: stick } };
  state.message = params.stop ? "带球 · 请求停球" : `带球 · 目标 ${params.speed.toFixed(1)} m/s`;
  paint();
  return true;
}

function suspendGamepad(message, preserveKeys = false) {
  const dirty = gamepad.shot !== null || state.order?.source === "gamepad";
  resetGamepad(preserveKeys);
  if (state.order?.source === "gamepad") stop(message);
  if (dirty) paint();
}

function gamepadStatus(mode) {
  const status = $("gamepad-status");
  if (status.dataset.mode === mode) return;
  status.dataset.mode = mode;
  status.textContent = {
    disconnected: "手柄未连接", connected: "手柄已连接", unmapped: "手柄键位不兼容",
    unavailable: "手柄不可用", screen: "屏幕摇杆", keys: "方向键",
  }[mode];
}

function publishObsGamepad(pad, now) {
  if (!obsGamepad || obsGamepad.pending || now - obsGamepad.sentAt < 33) return;
  const body = JSON.stringify(pad ? {
    axes: Array.from(pad.axes).slice(0, 4),
    buttons: Array.from(pad.buttons, b => ({ pressed: b.pressed, value: b.value })).slice(0, 17),
  } : null);
  if (body === obsGamepad.body && now - obsGamepad.sentAt < 500) return;
  Object.assign(obsGamepad, { body, sentAt: now, pending: true });
  void fetch("/api/obs/gamepad", { method: "POST", headers: { "Content-Type": "application/json" }, body })
    .catch(() => {})
    .finally(() => { obsGamepad.pending = false; });
}

function pollGamepad(now) {
  let pads = [];
  try { pads = Array.from(navigator.getGamepads?.() ?? []); }
  catch {
    if (screenControls.hidden) {
      suspendGamepad("手柄不可用 · 已停步");
      gamepadStatus("unavailable");
      return;
    }
  }
  const usable = p => p?.connected && p.mapping === "standard";
  const physical = pads.find(p => usable(p) && p.index === gamepad.index) || pads.find(usable);
  if (obsGamepad && document.hasFocus() && !document.hidden) publishObsGamepad(physical, now);
  if (trials?.menu(physical) || rooms?.poll(physical, menu) || subview) return;
  if (home?.poll(physical, menu)) return;
  if (!game?.menu(physical)) menu.poll(physical, state.status === "live");
  if (game?.blocking || trials?.blocking) return;
  const keys = keyboard.read();
  const pad = keys || (screenControls.hidden ? physical : screenPad);
  const index = pad?.index ?? null;
  if (index !== gamepad.index) {
    suspendGamepad("已切换输入 · 已停步", Boolean(keys));
    gamepad.index = index;
    if (keys) {
      // The keydown itself is a fresh input; it cannot predate focus or entry.
      gamepad.input.sample({ axes: [], buttons: [] });
    }
  }
  gamepadStatus(keys ? "keys" : pad === screenPad ? "screen" : pad ? "connected" : pads.some(p => p?.connected) ? "unmapped" : "disconnected");
  if (!pad) return;
  if (controls.open || settings.open || !document.hasFocus() || document.hidden || !canAct() || !Number.isFinite(state.obs.self.yaw) ||
      (use3D() && !sceneReady())) {
    suspendGamepad("手柄输入中断 · 已停步");
    return;
  }
  if (state.dribbleDrag) return;
  const input = gamepad.input.sample(pad, {
    rotation: scene.heading || 0, deadzone: preferences.deadzone / 100,
    swap: pad === physical && preferences.preset === "swap",
  });
  if (!input) return;
  const ball = inputBall();
  const { left, right, head } = input;
  const meter = $("input-meter");
  const effort = input.shooting ? (pad === screenPad ? SCREEN_SHOT_POWER : right.power) : left.power || right.power;
  meter.hidden = !preferences.input || !(effort || input.dribbling || input.shooting);
  if (!meter.hidden) {
    meter.firstElementChild.textContent = input.shooting ? "射门" : input.dribbling ? "带球" : left.power ? "跑位" : "朝向";
    meter.querySelector("meter").value = effort;
    meter.lastElementChild.textContent = `${Math.round(effort * 100)}%`;
  }
  if (!ball && (input.action || input.shooting || (input.dribbling && !activeDribble("gamepad")))) {
    state.message = "看不到球 · 转头找球";
  }
  const previousShot = gamepad.shot;
  const shooting = input.shooting && ball && !state.aim && knows("shoot_stream");
  const power = pad === screenPad ? SCREEN_SHOT_POWER : right.power;
  gamepad.shot = shooting ? {
    ...kickTarget("shot", right, power, state.obs, ball, state.config.field || DEFAULT_FIELD,
      state.config.teams[state.seat]), power,
  } : null;
  if (shooting) {
    if (!previousShot || now - gamepad.driveAt >= INPUT_STREAM_MS) {
      const { heading, speed } = gamepad.shot;
      const seq = command("shoot_stream", { heading_world: heading, speed }, INPUT_WATCHDOG_S);
      if (seq !== null) {
        gamepad.driveAt = now;
        gamepad.vectors = null;
        state.marker = null;
        state.order = { kind: "shoot", skill: "shoot_stream", seq, source: "gamepad" };
        state.message = "射门";
        paint();
      }
    }
    return;
  }
  const carrying = activeDribble("gamepad");
  if (input.dribbling && (ball || carrying) && !state.aim && knows("dribble")) {
    streamDribble(left, "gamepad", now);
    return;
  }
  const leavingBallSkill = Boolean(previousShot || carrying);
  if (!leavingBallSkill && input.action && ball && !state.aim) {
    let seq = null;
    if (input.action === "chase") {
      seq = chase(null, "gamepad");
    } else if (knows("shoot")) {
      const labels = { pass: "短传", through: "直塞" };
      const shot = kickTarget(input.action, right.power ? right : left, null, state.obs, ball,
        state.config.field || DEFAULT_FIELD, state.config.teams[state.seat], preferences.assist);
      seq = chase({ ...shot, label: labels[input.action] }, "gamepad");
    }
    if (seq !== null) {
      state.marker = null;
      yieldGamepad();
      paint();
      return;
    }
  }
  const walkOptions = state.caps.skills?.walk?.params;
  const headInput = Boolean(head.yaw || head.pitch) && walkOptions && Object.hasOwn(walkOptions, "head_yaw");
  const manual = input.driving && !state.aim && knows("walk");
  const driving = manual && Boolean(leavingBallSkill || left.power || right.power || headInput || gamepad.head);
  if (driving) {
    if (leavingBallSkill || now - gamepad.driveAt >= INPUT_STREAM_MS) {
      if (headInput) {
        const dt = clamp((now - gamepad.driveAt) / 1000, 0.065, 0.1);
        gamepad.head = moveHead(gamepad.head, state.obs.self, head, dt);
      }
      const params = {
        ...walkParams(left, right, state.obs.self.yaw, state.caps.velocity_limits),
        ...gamepad.head,
      };
      const seq = command("walk", params, INPUT_WATCHDOG_S);
      if (seq !== null) {
        const hadVectors = gamepad.vectors;
        gamepad.vectors = left.power || right.power ? { left, right } : null;
        gamepad.driveAt = now;
        state.marker = null;
        state.order = { kind: "drive", skill: "walk", seq, source: "gamepad" };
        state.message = left.power ? "跑动" : right.power ? "转身" : headInput ? "转动头部" :
          gamepad.head ? "保持视野" : "待命";
        if (leavingBallSkill || hadVectors || gamepad.vectors) {
          paint();
          return;
        }
      }
    }
  } else if (state.order?.kind === "drive" || leavingBallSkill) {
    gamepad.vectors = null;
    stop();
    paint();
    return;
  }
  if (leavingBallSkill) paint();
}

window.addEventListener("gamepaddisconnected", ({ gamepad: pad }) => {
  if (pad.index !== gamepad.index) return;
  gamepad.index = null;
  suspendGamepad("手柄已断开 · 已停步");
});
function pollControls(now) {
  requestAnimationFrame(pollControls);
  pollPointerDribble(now);
  pollGamepad(now);
}
requestAnimationFrame(pollControls);

function clearDribbleDrag() {
  const drag = state.dribbleDrag;
  state.dribbleDrag = null;
  if (drag && canvas.hasPointerCapture(drag.id)) canvas.releasePointerCapture(drag.id);
}

function cancelPointerDribble(message) {
  if (activeDribble("pointer")) stop(message);
  else clearDribbleDrag();
}

function pollPointerDribble(now) {
  const drag = state.dribbleDrag;
  if (!drag) return;
  if (!canAct() || (use3D() && !sceneReady())) {
    cancelPointerDribble("操控中断 · 已停步");
    paint();
    return;
  }
  if (now - drag.startedAt < DRIBBLE_HOLD_MS || !drag.stick) return;
  if ((!drag.started || !activeDribble("pointer")) && (!drag.stick.power || !inputBall())) return;
  if (streamDribble(drag.stick, "pointer", now) && !drag.started) {
    drag.started = true;
    canvas.style.cursor = "grabbing";
  }
}

function pointerDribbleStick(start, end, distance) {
  if (distance <= DRAG_DEAD_ZONE_PX) return CENTERED_STICK;
  // Use one camera frame for both points so following the robot does not add drag.
  const from = world(start), to = world(end);
  if (!from || !to) return null;
  return { heading: Math.atan2(to.y - from.y, to.x - from.x),
    power: clamp((distance - DRAG_DEAD_ZONE_PX) / (DRIBBLE_FULL_DRAG_PX - DRAG_DEAD_ZONE_PX), 0, 1) };
}

function pointerMoveTo(event, ball = inputBall()) {
  if (ball && hitBall(event, ball)) chase();
  else moveTo(world(event));
}

function releasePointerDribble(drag, click) {
  clearDribbleDrag();
  if (drag.started) {
    if (canAct()) streamDribble(CENTERED_STICK, "pointer", performance.now(), true);
    else cancelPointerDribble();
  } else if (click && !drag.moved && canAct() && (!use3D() || (sceneReady() && !scene.resizing))) {
    pointerMoveTo(drag.start);
  }
}

function setScreenStick(x, y) {
  const length = Math.max(1, Math.hypot(x, y));
  screenPad.axes[0] = x / length;
  screenPad.axes[1] = y / length;
  screenStick.style.setProperty("--stick-x", `${screenPad.axes[0] * 31}px`);
  screenStick.style.setProperty("--stick-y", `${screenPad.axes[1] * 31}px`);
}

function resetScreenPad() {
  for (const control of [screenStick, screenShot]) {
    const id = control.activePointer;
    control.activePointer = null;
    if (id != null && control.hasPointerCapture(id)) control.releasePointerCapture(id);
  }
  setScreenStick(0, 0);
  screenPad.buttons[7] = undefined;
}

function bindScreenPointer(control, change, release) {
  control.addEventListener("pointerdown", event => {
    if (event.button !== 0 || control.activePointer != null || !canAct() || (use3D() && !sceneReady())) return;
    event.preventDefault();
    control.activePointer = event.pointerId;
    control.setPointerCapture(event.pointerId);
    change(event);
  });
  control.addEventListener("pointermove", event => {
    if (event.pointerId === control.activePointer) change(event);
  });
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    control.addEventListener(type, event => {
      if (event.pointerId !== control.activePointer) return;
      control.activePointer = null;
      release();
    });
  }
}

bindScreenPointer(screenStick, event => {
  const rect = screenStick.getBoundingClientRect();
  setScreenStick((event.clientX - rect.left - rect.width / 2) / 31,
    (event.clientY - rect.top - rect.height / 2) / 31);
}, () => setScreenStick(0, 0));
bindScreenPointer(screenShot, () => { screenPad.buttons[7] = { pressed: true }; },
  () => { screenPad.buttons[7] = undefined; });
screenShot.addEventListener("keydown", event => {
  if (!["Space", "Enter"].includes(event.code)) return;
  event.preventDefault();
  if (!event.repeat) screenPad.buttons[7] = { pressed: true };
});
for (const type of ["keyup", "blur"]) {
  screenShot.addEventListener(type, event => {
    if (type === "keyup") {
      if (!["Space", "Enter"].includes(event.code)) return;
      event.preventDefault();
    }
    screenPad.buttons[7] = undefined;
  });
}
$("screen-toggle").onclick = () => {
  screenControls.hidden = !screenControls.hidden;
  $("screen-toggle").setAttribute("aria-pressed", String(!screenControls.hidden));
  suspendGamepad("已切换输入 · 已停步");
  gamepad.index = screenControls.hidden ? null : screenPad.index;
};

let zoomResize;
function setZoom(zoom) {
  if (zoom === state.zoom) return;
  state.zoom = zoom;
  $("zoom-in").disabled = zoomByWheel(zoom, -1, 0) === zoom;
  $("zoom-out").disabled = zoomByWheel(zoom, 1, 0) === zoom;
  // Apply the camera motion immediately, but allocate only once per wheel gesture.
  clearTimeout(zoomResize);
  zoomResize = setTimeout(() => {
    scene.renderZoom = state.zoom;
    paint();
  }, 120);
  paint();
}
$("zoom-in").onclick = () => setZoom(zoomByWheel(state.zoom, -150, 0));
$("zoom-out").onclick = () => setZoom(zoomByWheel(state.zoom, 150, 0));
canvas.addEventListener("wheel", event => {
  if (event.ctrlKey || !event.deltaY) return;
  event.preventDefault();
  setZoom(zoomByWheel(state.zoom, event.deltaY, event.deltaMode));
}, { passive: false });

canvas.addEventListener("contextmenu", event => event.preventDefault());
canvas.addEventListener("pointerdown", event => {
  state.pointer = event;
  if (state.dribbleDrag) return;
  if (event.button === 2 || (event.button === 0 && event.ctrlKey)) {
    event.preventDefault();
    canvas.focus({ preventScroll: true });
    if (state.aim) state.aim = null;
    else if (canAct() && (!use3D() || (sceneReady() && !scene.resizing))) {
      yieldGamepad();
      const ball = inputBall();
      if (event.button === 2 && ball && knows("dribble") && world(event)) {
        if (state.order?.kind === "drive") stop();
        canvas.setPointerCapture(event.pointerId);
        state.dribbleDrag = { start: event, id: event.pointerId, startedAt: performance.now(),
          moved: false, started: false, stick: CENTERED_STICK };
      } else pointerMoveTo(event, ball);
    }
    paint();
    return;
  }
  if (event.button !== 0 || !canAct() || state.aim || (use3D() && (!sceneReady() || scene.resizing))) return;
  const ball = inputBall(), touch = event.pointerType === "touch";
  if (!(ball && knows("shoot") && (!touch || hitBall(event, ball)))) {
    if (touch) { yieldGamepad(); moveTo(world(event)); paint(); }
    return;
  }
  if (!world(event, ball.z)) return;
  yieldGamepad();
  if (state.order?.kind === "drive" || activeDribble("pointer")) stop();
  canvas.setPointerCapture(event.pointerId);
  state.aim = { start: event, end: event, id: event.pointerId, touch };
  paint();
});
canvas.addEventListener("pointermove", event => {
  state.pointer = event;
  if (state.aim?.id === event.pointerId) state.aim.end = event;
  const drag = state.dribbleDrag;
  if (drag?.id === event.pointerId) {
    if (!(event.buttons & 2)) releasePointerDribble(drag, false);
    else {
      const distance = Math.hypot(event.clientX - drag.start.clientX, event.clientY - drag.start.clientY);
      drag.moved ||= distance > DRAG_DEAD_ZONE_PX;
      drag.stick = pointerDribbleStick(drag.start, event, distance);
    }
  }
  paint();
});
canvas.addEventListener("pointerleave", () => { state.pointer = null; paint(); });
canvas.addEventListener("pointerup", event => {
  const drag = state.dribbleDrag;
  if (event.button === 2 && drag?.id === event.pointerId) {
    releasePointerDribble(drag, true);
    paint();
    return;
  }
  if (event.button !== 0 || state.aim?.id !== event.pointerId) return;
  const ball = inputBall(), { start, touch } = state.aim;
  const dragged = Math.hypot(event.clientX - start.clientX, event.clientY - start.clientY) >= 7;
  const shot = aimShot(ball, event);
  state.aim = null;
  if (canAct() && shot) {
    if (dragged && shot.power > 0.012) {
      state.marker = { x: shot.x, y: shot.y, kind: "shoot", time: performance.now() };
      chase(shot);
    }
    else if (touch && !dragged) chase();
  }
  paint();
});
for (const type of ["pointercancel", "lostpointercapture"]) {
  canvas.addEventListener(type, event => {
    if (state.dribbleDrag?.id === event.pointerId) cancelPointerDribble();
    else if (state.aim?.id === event.pointerId) state.aim = null;
    else return;
    paint();
  });
}
window.addEventListener("blur", () => {
  state.aim = null;
  cancelPointerDribble("页面失焦 · 已停步");
  suspendGamepad("页面失焦 · 已停步");
  paint();
});
window.addEventListener("keydown", event => {
  if (controls.open || settings.open || event.repeat || event.target.matches("input, select, [contenteditable]")) return;
  if (event.code === "Escape" && (state.aim || state.dribbleDrag)) {
    state.aim = null; cancelPointerDribble(); paint();
  }
  else if (event.code === "KeyS" && state.status === "live") { keyboard.clear(); yieldGamepad(); stop(); paint(); }
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    cancelPointerDribble("页面已隐藏 · 已停步");
    suspendGamepad("页面已隐藏 · 已停步");
  }
  if (document.hidden && (state.order?.kind === "move" || state.aim)) {
    state.aim = null;
    if (state.order?.kind === "move") stop();
  }
});
window.addEventListener("pagehide", () => state.socket?.close());
$("seat").onchange = () => { $("force").checked = false; updateHUD(); };
$("force").onchange = updateHUD;
$("claim").onclick = () => connect();
let controlsOpener;
$("lobby-controls").onclick = $("controls-open").onclick = $("shot-state").onclick = event => {
  controlsOpener = event.currentTarget;
  state.aim = null;
  cancelPointerDribble("查看操作说明 · 已停步");
  suspendGamepad("查看操作说明 · 已停步");
  controls.showModal();
  paint();
};
controls.addEventListener("close", () => controlsOpener?.focus());
$("scene-retry").onclick = () => mountScene(state.renderToken);
function switchCamera(mode) {
  if (!three() || !scene.canvas) return;
  $("camera").value = mode;
  state.aim = null;
  cancelPointerDribble("切换镜头 · 已停步");
  suspendGamepad("切换镜头 · 已停步");
  scene.setCamera(mode);
  setZoom(1);
}
$("camera").onchange = () => {
  preferences.camera = $("camera").value;
  settings.save();
  canvas.focus({ preventScroll: true });
};
let preferredMode = preferences.camera;
const settings = settingsCenter(() => {
  syncGraphics?.();
  home?.configure();
  scene.configure?.();
  if (preferredMode !== preferences.camera) switchCamera(preferences.camera);
  preferredMode = preferences.camera;
  paint();
}, () => {
  state.aim = null;
  cancelPointerDribble("设置 · 已停步");
  suspendGamepad("设置 · 已停步");
  if (["move", "chase", "shoot"].includes(state.order?.kind)) stop("设置 · 已停步");
});
$("follow").onclick = () => {
  scene.follow = !scene.follow;
  $("follow").setAttribute("aria-pressed", String(scene.follow));
  $("follow").querySelector("span").textContent = scene.follow ? "跟随" : "全场";
  setZoom(1);
  paint();
};
$("full").onclick = () => {
  (document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen()).catch(() => {});
};
document.addEventListener("fullscreenchange", () => {
  $("full").querySelector("img").src = `/icons/${document.fullscreenElement ? "minimize" : "maximize"}.svg`;
});
$("release").onclick = () => {
  state.releasing = send({ type: "release", id: state.seq++, reason: "player_left" });
  resetGamepad();
  clearDribbleDrag();
  state.aim = null;
  state.order = null;
  state.marker = null;
  if (state.releasing) scene.detach();
  paint();
};
$("chase").onclick = () => { yieldGamepad(); chase(); paint(); };
$("stop").onclick = () => { yieldGamepad(); stop(); paint(); };
$("recover").onclick = () => {
  const seq = command("get_up", { trigger: "manual", trigger_manual: true });
  state.order = { kind: "recover", skill: "get_up", seq };
  state.message = "已下达起身";
  paint();
};
setInterval(() => {
  if (state.status !== "live" || state.releasing) return;
  if (state.order?.kind === "move" && performance.now() - state.seenAt > 900) stop("观测中断 · 指令取消");
  else if (state.order?.kind === "move" && use3D() && performance.now() - scene.frameAt > 1300) stop("3D 画面中断 · 已停步");
  if (state.marker || (use3D() && !sceneReady())) paint();
  else updateHUD();
}, 100);
setInterval(() => {
  if (state.status === "live" && !state.releasing) send({ type: "ping" });
  else if (state.status === "idle") void refreshConfig();
}, 2000);
new ResizeObserver(paint).observe(canvas);
turf.onload = paint;
turf.src = "/turf.png";
void refreshConfig();
