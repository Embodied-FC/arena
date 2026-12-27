import {createReadyEditor} from "./ready.js";

const STATE = {
  initial: "赛前待命", ready: "准备", set: "就位", playing: "比赛中",
  finished: "本阶段结束", timeout: "暂停",
};
const PERIOD = {
  first_half: "上半场", second_half: "下半场", first_extra_half: "加时上半场",
  second_extra_half: "加时下半场", penalty_shootout: "点球大战",
};
const RESTART = {
  kickoff: "开球", throw_in: "界外球", goal_kick: "球门球", corner_kick: "角球", corner: "角球",
  direct_free_kick: "直接任意球", indirect_free_kick: "间接任意球", penalty_kick: "点球",
};
const FIRST_ACTION = ["resume", "ready", "set", "play", "switch_half", "drop_ball", "finish_set_play"];
const ACTION = {
  ready: "进入准备", set: "吹哨就位", play: "开始比赛", finish: "结束本阶段",
  switch_half: "切换半场", half_time: "结束本阶段", pause: "紧急停止", resume: "解除紧急停止", goal: "确认进球",
  finish_set_play: "结束当前定位球", drop_ball: "坠球", penalize: "判罚", unpenalize: "解除判罚",
  set_ready_positions: "保存准备站位预设", apply_ready_positions: "应用准备站位",
};
const PENALTY = {
  leaving_the_field: "擅自离场", incapable_robot: "机器人失去行动能力",
  illegal_positioning: "非法站位", illegal_position: "非法站位", manual: "手动罚下", pushing: "推搡",
  motion_in_set: "就位阶段移动", motion_in_stop: "停止阶段移动",
  ball_manipulation: "非法控球", fallen_inactive: "倒地不动", pickup: "请求移出",
  local_game_stuck: "阻碍比赛恢复", player_pushing: "推搡",
  illegal_ball_contact: "非法触球", illegal_motion_in_set: "就位阶段移动",
  illegal_motion_in_stop: "停止阶段移动", illegal_defender: "非法防守站位",
  request_for_pickup: "请求移出", request_for_pick_up: "请求移出", picked_up: "已移出",
  local_game_stuck_or_incapable: "阻碍比赛或失去行动能力",
  caution: "警告", cautioned: "已警告", send_off: "罚出场", sent_off: "已罚出场",
  ball_holding: "持球违规", playing_with_arms_hands: "手臂触球",
  unsporting_behavior: "违背体育道德", unsporting_behaviour: "违背体育道德",
  inactive: "未参与比赛", substitute: "替补", substitute_player: "替补",
};
// The same order as the v7 PenaltyPanel; disabled reasons keep their position.
const PENALTY_CALLS = [
  "pushing", "incapable_robot", "leaving_the_field", "illegal_position",
  "motion_in_set", "motion_in_stop", "ball_holding", "local_game_stuck",
  "request_for_pick_up", "playing_with_arms_hands", "caution", "send_off",
];
const TEAM_CALLS = [
  null, "direct_free_kick", "indirect_free_kick", "penalty_kick", "throw_in", "goal_kick", "corner_kick",
];
const EVIDENCE = {
  review_reason: "复核原因", x: "纵向坐标（米）", y: "横向坐标（米）",
  base_z: "机体高度（米）", fallen_s: "持续倒地（秒）", team: "队号", robot_id: "机器人 ID",
  ball_distance_m: "距球（米）", required_distance_m: "应距球（米）",
  outside_s: "持续出界（秒）", distance_m: "距离（米）", z: "高度（米）",
  phase: "比赛阶段", duration_s: "持续时间（秒）", threshold_s: "阈值（秒）",
  robot_position_m: "机器人位置（米）", free_kick_radius_m: "发球避让半径（米）",
  boundary: "边界", boundary_clearance_m: "越界距离（米）", upright_cos: "直立方向余弦",
  failed_attempts: "恢复失败次数", threshold_attempts: "恢复失败次数阈值",
  match_clock_s: "比赛时间（秒）", ball: "球的位置（米）", restart_position: "发球位置（米）",
};
const EVIDENCE_VALUE = {
  near_ball_restart_required: "球员在发球避让区内，需要复核",
  robot_contact: "检测到接触，需裁判复核",
  outside_at_start: "计时开始前已在边界外",
  recovery_unverified: "未确认机器人尝试自行恢复",
  carpet: "地毯边界", field_of_play: "比赛场地边界",
  "last touch unknown": "无法确认最后触球队伍",
  "restart requires referee confirmation": "发球归属需要裁判确认",
  "goal not awarded by official GameController": "官方内核未判进球",
};
const ERROR = {
  400: "裁判操作请求有误。",
  401: "裁判授权无效，请从比赛入口重新打开。",
  403: "裁判授权无效，请从比赛入口重新打开。",
  404: "当前比赛未启用官方 GameController。",
  409: "官方 GameController 拒绝了操作，裁判台将刷新状态。",
  503: "官方 GameController 暂不可用，正在重新连接。",
};
const READY_ERROR = {
  "outside the field of play": "位置超出比赛场地。",
  "too close to a goalpost": "位置过于靠近球门柱。",
  "defend from your own half outside the centre circle": "防守方必须在本方半场且位于中圈之外。",
  "crossing halfway requires staying in the centre circle": "开球方跨过中线的球员必须留在中圈内。",
  "too close to the ball on the centre mark": "位置过于靠近中点处的球。",
  "too close to the current ball position": "应用失败：站位过于靠近当前的球。",
  "positions overlap": "球员间距不足，请把站位分开。",
  "formations can only be saved before kickoff": "比赛阶段已变更，当前无法保存站位。",
  "only the current kickoff formation can be applied in READY": "当前不可应用该预设。请核对开球方和比赛阶段。",
};
const EFFECT = {
  penalty_timer_started: "开始罚时", penalty_timer_stopped: "暂停罚时", penalty_cleared: "解除判罚",
};

const node = (id) => document.getElementById(id);
const notice = (text, tone = "") => {
  const target = node("notice-text");
  if (target.textContent !== text) target.textContent = text;
  node("notice").dataset.tone = tone;
};
const element = (tag, cls, text) => {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
};
const clock = (value, rounding = Math.ceil) => {
  if (!Number.isFinite(value)) return "--:--";
  const seconds = rounding(Math.abs(value));
  return `${value < 0 ? "−" : ""}${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
};
const penaltyLabel = (value) => PENALTY[value] ?? value ?? "判罚";
const label = (item) => {
  if (["restart", "out", "free_kick"].includes(item.op)) return RESTART[item.kind];
  if (item.op === "unpenalize" && item.force) return "提前解除";
  if (item.op === "set_automatic_calls") return item.enabled ? "启用自动判罚" : "暂停自动判罚";
  return ACTION[item.op];
};
const key = (a) => JSON.stringify([a.op, a.team, a.player, a.kind, a.call, a.force, a.enabled]);
const penaltyControl = (action, player) => {
  if (action.force) return label(action);
  if (!(player.penalty_duration_seconds > 0)) return label(action);
  if (player.penalty_seconds == null) return "开始罚时";
  if (player.penalty_seconds > 0) return "暂停罚时";
  return label(action);
};
const allActions = new Map();
const rendered = new Map();
const playerStatus = new Map();
const teamControls = new Map();
const penaltyControls = new Map();
let legalPenaltyCalls = new Set();
let selectedPenalty = null;
let shiftHeld = false;
let token = location.hash.slice(1);
let latest = null;
let connection = "connecting";
let pending = null;
let dialogAction = null;
let pollTimer;
let polling;
let nextPoll = 700;
let uncertainReceipt = false;
let commandFeedback = null;
const readyEditor = createReadyEditor((action, params, done) => send(key(action), label(action), params, done));

function whenChanged(id, value, redraw) {
  const serial = JSON.stringify(value);
  if (rendered.get(id) === serial) return;
  rendered.set(id, serial);
  redraw(node(id));
}

function buttonWithLabel(text, cls = "") {
  const button = element("button", `button ${cls}`, text);
  button.type = "button";
  return button;
}

function commandButton(action, cls = "", text = label(action)) {
  const button = buttonWithLabel(text, cls);
  button.dataset.action = key(action);
  if (action.op === "pause") {
    button.setAttribute("aria-keyshortcuts", "Space");
    button.title = `${text}（空格）`;
  }
  return button;
}

function setConnection(next) {
  if (connection !== next) node("connection-text").textContent = {
    online: "已连接", connecting: "正在连接", offline: "连接中断", denied: "需要裁判授权",
  }[next];
  connection = next;
  node("connection").dataset.state = next;
  node("scoreboard").dataset.stale = String(next !== "online" && latest !== null);
  node("retry").hidden = next !== "offline";
  syncControls();
}

function syncControls() {
  const disabled = connection !== "online" || Boolean(pending);
  for (const target of document.querySelectorAll("[data-action]")) {
    const {action} = target.dataset;
    target.disabled = disabled || !allActions.has(action);
    target.classList.toggle("working", action === pending);
  }
  for (const [reason, button] of penaltyControls) {
    button.disabled = disabled || !legalPenaltyCalls.has(reason);
    button.setAttribute("aria-pressed", String(reason === selectedPenalty));
  }
  const selecting = selectedPenalty !== null;
  const hint = node("penalty-hint");
  const help = selecting ? `${penaltyCallLabel(selectedPenalty)}：点亮起的球员，或再点该项取消。` :
    "选择判罚后点球员；未选择时，点击被罚球员调整罚时，按住 Shift 点击可提前解除。";
  if (hint.textContent !== help) hint.textContent = help;
  for (const players of playerStatus.values()) {
    for (const entry of players.values()) {
      const {button, operation, team, player} = entry;
      const action = playerAction(team, player.number, shiftHeld);
      button.disabled = disabled || !action;
      button.classList.toggle("penalty-target", selecting && !button.disabled);
      button.classList.toggle("working", Boolean(pending && action && key(action) === pending));
      const text = action ? selecting ? "判罚" : penaltyControl({...action, force: shiftHeld}, player) : "";
      if (operation.textContent !== text) operation.textContent = text;
      operation.hidden = !text;
    }
  }
  if (dialogAction && (disabled || !allActions.has(dialogAction))) node("confirm").close();
  readyEditor.render(latest, !disabled);
}

function drawScore(state, teams) {
  const stage = node("phase");
  stage.textContent = state.stopped ? "紧急停止" : (STATE[state.state] ?? state.state ?? "未知阶段");
  stage.dataset.tone = state.stopped || state.state === "timeout" ? "caution" : state.state === "playing" ? "live" : "idle";
  const runningClock = clock(state.primary_seconds);
  if (node("clock").textContent !== runningClock) node("clock").textContent = runningClock;
  node("period").textContent = PERIOD[state.phase] ?? state.phase ?? "官方比赛时钟";
  const kickTeam = state.teams.find((team) => team.id === state.kicking_team);
  const secondary = Number.isFinite(state.secondary_seconds) ? clock(state.secondary_seconds) : "";
  const restart = RESTART[state.set_play] ?? state.set_play;
  node("ball-note").hidden = !restart && !kickTeam && !secondary;
  const teamLabel = !restart && kickTeam && state.state === "initial" ? `${kickTeam.name} 开球` : kickTeam?.name;
  node("ball-note").textContent = [restart, teamLabel, secondary && `阶段剩余 ${secondary}`].filter(Boolean).join(" · ");
  for (const [index, side] of ["a", "b"].entries()) {
    const team = teams[index];
    if (!team) continue;
    const color = state.teams[0]?.id === team.id ? "var(--blue)" : "var(--red)";
    for (const item of [node(`score-team-${side}`), node(`roster-${side}`)]) {
      item.style.setProperty("--team-color", color);
    }
    node(`team-${side}`).textContent = team.name || `队伍 ${team.id}`;
    node(`score-${side}`).textContent = team.score ?? "–";
    node(`team-number-${side}`).textContent = `队号 ${team.id}`;
    node(`roster-title-${side}`).textContent = team.name || `队伍 ${team.id}`;
  }
}

function drawActions(state, actions, pendingOut, automaticCalls) {
  const general = actions.filter((action) => action.team == null && action.op !== "set_automatic_calls" &&
    (action.op !== "drop_ball" || pendingOut) && label(action));
  const hero = FIRST_ACTION.find((name) => general.some((item) => item.op === name));
  whenChanged("primary-actions", [general.map(key), state.state], (section) => {
    const buttons = [...general].sort((a, b) => Number(b.op === hero) - Number(a.op === hero)).map((action) =>
      commandButton(action, action.op === hero ? "lead" : ["pause", "finish"].includes(action.op) ? "danger" : "subtle"));
    section.replaceChildren(...(buttons.length ? buttons : [element("p", "empty", "当前阶段没有可用的比赛操作")]));
  });
  node("out-review").hidden = !pendingOut;
  node("out-review").textContent = {
    goal: "门线事件待复核。请确认进球、指定发球，或选择坠球。",
    foul: "犯规待复核。请确认发球队伍和发球方式，或选择坠球。",
  }[pendingOut?.kind] ?? "出界待复核。请指定发球队伍和发球方式，或选择坠球。";
  node("auto-state").hidden = typeof automaticCalls !== "boolean";
  node("auto-state").textContent = automaticCalls ? "自动判罚开启" : "自动判罚已关";
  const auto = actions.find((action) => action.op === "set_automatic_calls");
  node("auto-actions").hidden = !auto;
  whenChanged("auto-actions", auto ? key(auto) : null, (section) => {
    section.replaceChildren(...(auto ? [commandButton(auto, "subtle")] : []));
  });
}

function penaltyCallLabel(reason) {
  return {caution: "黄牌", send_off: "红牌"}[reason] ?? penaltyLabel(reason);
}

function playerAction(team, player, alternative) {
  if (selectedPenalty !== null) {
    return allActions.get(key({op: "penalize", team, player, call: selectedPenalty}));
  }
  // In v7, the legal unpenalize action also allows force=true with Shift.
  return allActions.get(key({op: "unpenalize", team, player})) ??
    allActions.get(key({op: "unpenalize", team, player, force: false})) ??
    (alternative ? allActions.get(key({op: "unpenalize", team, player, force: true})) : undefined);
}

function drawTeamActions(team, side, actions) {
  const buttons = teamControls.get(side);
  const available = new Map(actions.filter((a) =>
    a.team === team?.id && (a.op === "goal" || ["restart", "out", "free_kick"].includes(a.op)))
    .map((a) => [a.op === "goal" ? null : a.kind, a]));
  for (const [kind, button] of buttons) {
    const action = available.get(kind);
    if (action) button.dataset.action = key(action);
    else {
      delete button.dataset.action;
      button.disabled = true;
      button.classList.remove("working");
    }
  }
}

function drawRoster(team, side) {
  if (!team) return;
  const players = team.players ?? [];
  const roster = `players-${side}`;
  whenChanged(roster, [team.id, team.goalkeeper, players.map(({number, robot_id}) => [number, robot_id])], (list) => {
    const statusByNumber = new Map();
    list.replaceChildren(...players.map((player) => {
      const row = element("li", "player");
      const button = buttonWithLabel(null, "player-button subtle");
      const info = element("span", "player-info");
      const status = element("small");
      const operation = element("span", "player-operation");
      operation.hidden = true;
      info.append(element("strong", "", `${player.number} 号${player.number === team.goalkeeper ? " · 门将" : ""}`), status);
      button.append(info, operation);
      const entry = {team: team.id, player, button, status, operation};
      button.addEventListener("click", (ev) => {
        if (connection !== "online" || pending) return;
        const alternative = ev.shiftKey;
        const action = playerAction(team.id, player.number, alternative);
        if (!action) return;
        let description;
        if (action.op === "penalize") {
          description = penaltyCallLabel(action.call);
          if (action.call !== "motion_in_set") selectedPenalty = null;
        } else {
          description = penaltyControl({...action, force: alternative}, entry.player);
        }
        send(key(action), `${team.name} ${player.number} 号 · ${description}`,
          action.op === "unpenalize" ? {force: alternative} : undefined);
      });
      statusByNumber.set(player.number, entry);
      row.append(button);
      return row;
    }));
    playerStatus.set(side, statusByNumber);
    if (!players.length) list.append(element("li", "empty", "暂无球员状态"));
  });
  for (const player of players) {
    const entry = playerStatus.get(side).get(player.number);
    entry.player = player;
    const {status} = entry;
    status.classList.toggle("penalty", Boolean(player.penalty));
    const timedPenalty = Number.isFinite(player.penalty_seconds) && player.penalty_seconds > 0;
    const cautions = player.cautions > 0 ? ` · 警告 ${player.cautions} 次` : "";
    const text = player.penalty
      ? `${penaltyLabel(player.penalty)}${timedPenalty ? ` · ${clock(player.penalty_seconds)}` : player.penalty_seconds === 0 ? " · 时间已到" :
        player.penalty_duration_seconds > 0 ? ` · 待计时 ${clock(player.penalty_duration_seconds)}` : ""}${cautions}`
      : `${player.can_act ? "可行动" : "等待放行"}${cautions}`;
    if (status.textContent !== text) status.textContent = text;
  }
}

function eventLine(event, teams) {
  const row = element("li", "event");
  const stamp = element("time", "", clock(event.sim_time_s, Math.floor));
  stamp.title = "仿真时间";
  const auto = ["automatic_penalty", "automatic_review"].includes(event.kind);
  const review = event.kind === "automatic_review" || event.kind === "physics_review";
  const physics = event.source === "official_gc" || event.kind === "physics_review";
  const teamId = physics && ["out", "foul"].includes(event.kind) ? event.restart_team : event.team;
  const team = teams.find((entry) => entry.id === (physics && teamId != null ? teamId + 1 : teamId));
  const op = event.op ?? event.action ?? event.kind;
  const action = EFFECT[event.effect] ?? (op === "unpenalize" ? "调整判罚" :
    label(typeof event.action === "object" && event.action !== null ? event.action : {...event, op}));
  const target = [team?.name, event.player != null ? `${event.player} 号` : ""].filter(Boolean).join(" ") || event.robot_id;
  const body = element("span");
  if (event.accepted === false) body.append(element("b", "event-type review", "未执行"));
  if (auto || review) body.append(element("b", `event-type${review ? " review" : ""}`, review ? "待复核" : "自动判罚"));
  const message = auto ? [target, penaltyLabel(event.reason)].filter(Boolean).join(" · ") : event.message ??
    [action || {out: "出界", goal: "进球", foul: "发球者二次触球", physics_review: "场上事件待复核"}[event.kind], target,
      event.call ? penaltyLabel(event.call) : null, RESTART[event.restart],
      review && event.reason ? EVIDENCE_VALUE[event.reason] ?? event.reason : null]
      .filter(Boolean).join(" · ");
  body.append(document.createTextNode(message || "官方状态更新"));
  row.append(stamp, body);
  const evidence = event.evidence ?? (physics ? Object.fromEntries(["ball", "restart_position"]
    .filter((field) => event[field] != null).map((field) => [field, event[field]])) : null);
  if (evidence && typeof evidence === "object" && Object.keys(evidence).length) {
    const details = element("details");
    const list = element("dl");
    details.append(element("summary", "", "查看证据"), list);
    for (const [name, value] of Object.entries(evidence)) {
      const display = typeof value === "number" ? Number(value.toFixed(3)).toString()
        : Array.isArray(value) && value.every((entry) => typeof entry === "number")
          ? value.map((entry) => Number(entry.toFixed(3))).join("，")
          : typeof value === "object" ? JSON.stringify(value) : (EVIDENCE_VALUE[value] ?? STATE[value] ?? String(value));
      list.append(element("dt", "", EVIDENCE[name] ?? name), element("dd", "", display));
    }
    row.append(details);
  }
  return row;
}

function drawEvents(events, teams) {
  node("event-count").textContent = events.length ? `最近 ${events.length} 条 · 仿真时间` : "仿真时间";
  // Reuse unchanged rows so opening evidence survives new feed entries.
  const list = node("events");
  if (!events.length) {
    if (!list.firstElementChild?.classList.contains("empty")) list.replaceChildren(element("li", "empty", "暂无裁判记录"));
    return;
  }
  const previous = new Map([...list.children].map((row) => [row.dataset.eventKey, row]));
  const next = [...events].reverse().map((event, index) => {
    const id = String(event.id ?? event.seq ?? `${events.length - index}:${JSON.stringify(event)}`);
    const current = previous.get(id);
    previous.delete(id);
    if (current) return current;
    const row = eventLine(event, teams);
    row.dataset.eventKey = id;
    return row;
  });
  if (next.length !== list.children.length || next.some((row, i) => row !== list.children[i])) {
    list.replaceChildren(...next);
  }
}

function accept(response) {
  if (!response?.state || !Array.isArray(response.state.teams) || !Array.isArray(response.actions)) {
    throw new Error("GameController 未返回完整状态");
  }
  latest = response;
  const {state, actions} = response;
  allActions.clear();
  for (const item of actions) if (label(item)) allActions.set(key(item), item);
  legalPenaltyCalls = new Set(actions.filter(({op}) => op === "penalize").map(({call}) => call));
  if (!legalPenaltyCalls.has(selectedPenalty)) selectedPenalty = null;
  const teams = state.teams[0]?.defends === "right" ? [...state.teams].reverse() : state.teams;
  drawScore(state, teams);
  drawActions(state, actions, response.pending_out, response.automatic_calls);
  for (const [index, side] of ["a", "b"].entries()) {
    drawTeamActions(teams[index], side, actions);
    drawRoster(teams[index], side);
  }
  drawEvents(Array.isArray(response.events) ? response.events : [], state.teams);
  setConnection("online");
}

async function request(path, signal, body) {
  const response = await fetch(`/api/gc/${path}`, {
    headers: {"Authorization": `Bearer ${token}`, ...(body && {"Content-Type": "application/json"})},
    method: body ? "POST" : "GET", ...(body && {body: JSON.stringify(body)}),
    cache: "no-store", signal,
  });
  const result = await response.json().catch(() => null);
  if (!response.ok) {
    const match = response.status === 409 && typeof result?.message === "string"
      ? Object.entries(READY_ERROR).find(([reason]) => result.message.endsWith(reason)) : null;
    const subject = match && result.message.match(/^((?:blue|red)_\d+(?: and (?:blue|red)_\d+)?): /)?.[1];
    const detail = match
      ? `${subject ? `${subject.replace(/blue_(\d+)/g, "蓝队 $1 号").replace(/red_(\d+)/g, "红队 $1 号").replace(" and ", "、")}：` : ""}${match[1]}`
      : response.status === 409 && result?.message?.startsWith?.("only one kicker may cross halfway")
        ? "开球方只可安排一名球员跨过中线。" : null;
    const error = new Error(detail ?? ERROR[response.status] ?? "裁判服务暂不可用。");
    error.code = response.status;
    throw error;
  }
  return result;
}

function schedule(delay) {
  clearTimeout(pollTimer);
  if (token && !pending && connection !== "denied") pollTimer = setTimeout(poll, delay);
}

function suspendPoll() {
  clearTimeout(pollTimer);
  polling?.abort();
  polling = null;
}

async function poll() {
  if (!token || pending || polling) return;
  const controller = new AbortController();
  polling = controller;
  const timeout = setTimeout(() => controller.abort(), 3000);
  try {
    const result = await request("state", controller.signal);
    if (polling !== controller) return;
    const recovered = connection !== "online";
    accept(result);
    nextPoll = 700;
    if (recovered) {
      if (commandFeedback) {
        notice(commandFeedback, "error");
        commandFeedback = null;
      } else notice(uncertainReceipt ? "已重新读取官方状态。上次操作未收到回执，请核对后再操作。"
        : "", uncertainReceipt ? "pending" : "");
      uncertainReceipt = false;
    }
  } catch (error) {
    if (polling !== controller) return;
    const denied = error.code === 401 || error.code === 403;
    setConnection(denied ? "denied" : "offline");
    const explanation = error.code ? error.message : "无法取得官方 GameController 状态。";
    notice(`${uncertainReceipt ? "上次操作未收到回执。 " : ""}${explanation}${latest ? " 目前显示最后一次收到的状态，操作已锁定。" : ""}`, "error");
    nextPoll = Math.min(nextPoll * 1.75, 4000);
  } finally {
    clearTimeout(timeout);
    if (polling === controller) {
      polling = null;
      schedule(nextPoll);
    }
  }
}

async function send(actionId, description, variables, done) {
  const action = allActions.get(actionId);
  if (!action || connection !== "online" || pending) return;
  suspendPoll();
  pending = actionId;
  syncControls();
  const actionName = description ?? label(action);
  notice(`正在确认：${actionName}…`, "pending");
  const {op, ...params} = action;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 6000);
  try {
    accept(await request("action", controller.signal, {action: op, ...params, ...variables}));
    done?.();
    notice(`已确认：${actionName}`, "success");
  } catch (error) {
    if (error.code === 401 || error.code === 403) {
      setConnection("denied");
      notice(error.message, "error");
    } else if (error.code >= 400 && error.code < 500) {
      readyEditor.reject(action, error.message);
      commandFeedback = error.message;
      setConnection("connecting");
      notice(error.message, "error");
    } else {
      uncertainReceipt = true;
      setConnection("offline");
      notice("未收到操作结果。正在重新读取官方状态，请核对比分或判罚后再操作。", "error");
    }
  } finally {
    clearTimeout(timeout);
    pending = null;
    syncControls();
    schedule(0);
  }
}

node("confirm").addEventListener("close", (ev) => {
  const action = dialogAction;
  dialogAction = null;
  if (ev.target.returnValue === "confirm" && action) send(action);
});
node("confirm").setAttribute("aria-labelledby", "confirm-title");
node("confirm").setAttribute("aria-describedby", "confirm-detail");
document.addEventListener("click", (ev) => {
  const button = ev.target.closest("[data-action]");
  const action = allActions.get(button?.dataset.action);
  if (!action || connection !== "online" || pending) return;
  const confirmation = action.op === "finish" ? "结束后该阶段将停止比赛，确定结束吗？" : null;
  if (confirmation) {
    dialogAction = key(action);
    node("confirm-title").textContent = label(action);
    node("confirm-detail").textContent = confirmation;
    node("confirm-action").textContent = `确认${label(action)}`;
    node("confirm").returnValue = "";
    node("confirm").showModal();
  } else send(key(action), button.textContent);
});

for (const reason of PENALTY_CALLS) {
  const button = buttonWithLabel(penaltyCallLabel(reason), "subtle");
  button.disabled = true;
  button.setAttribute("aria-pressed", "false");
  button.addEventListener("click", () => {
    if (connection !== "online" || pending || !legalPenaltyCalls.has(reason)) return;
    selectedPenalty = selectedPenalty === reason ? null : reason;
    syncControls();
  });
  penaltyControls.set(reason, button);
  node("penalty-actions").append(button);
}
for (const side of ["a", "b"]) {
  const buttons = new Map();
  for (const kind of TEAM_CALLS) {
    const button = buttonWithLabel(kind ? RESTART[kind] : ACTION.goal, kind ? "subtle" : "subtle team-goal");
    button.disabled = true;
    buttons.set(kind, button);
    node(`team-actions-${side}`).append(button);
  }
  teamControls.set(side, buttons);
}

function showShift(active) {
  if (shiftHeld === active) return;
  shiftHeld = active;
  syncControls();
}

// Space may change :focus-visible even on a button focused by the pointer.
// Retain native Space activation only when the button was focused without one.
let pointerButton = null;
document.addEventListener("pointerdown", (ev) => {
  pointerButton = ev.target?.closest?.("button, a[href]") ?? null;
});
document.addEventListener("focusin", (ev) => {
  if (ev.target !== pointerButton) pointerButton = null;
});
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Shift") showShift(true);
  if (ev.defaultPrevented || ev.isComposing || node("confirm").open ||
      ev.target?.closest?.("input, select, textarea, summary, [contenteditable]:not([contenteditable='false'])")) return;
  if (ev.key === "Escape" && selectedPenalty !== null && !pending) {
    selectedPenalty = null;
    syncControls();
  }
  if (ev.key !== " " || ev.ctrlKey || ev.metaKey || ev.altKey || ev.shiftKey) return;
  if (ev.target?.matches?.("button, a[href]") && ev.target !== pointerButton) return;
  const pause = key({op: "pause"});
  if (connection !== "online" || (!allActions.has(pause) && !ev.repeat)) return;
  ev.preventDefault();
  if (!ev.repeat) send(pause);
});
document.addEventListener("keyup", (ev) => {
  if (ev.key === "Shift") showShift(ev.shiftKey);
});
window.addEventListener("blur", () => showShift(false));

node("retry").addEventListener("click", () => {
  suspendPoll();
  setConnection("connecting");
  notice("正在重新读取官方状态…", "pending");
  poll();
});
function readToken() {
  token = location.hash.slice(1);
  selectedPenalty = null;
  suspendPoll();
  if (!token || !/^[A-Za-z0-9_-]+$/.test(token)) {
    token = "";
    setConnection("denied");
    notice("请从比赛启动时提供的裁判入口打开此页。", "error");
  } else {
    setConnection("connecting");
    notice("等待官方 GameController 状态…");
    poll();
  }
}
window.addEventListener("hashchange", readToken);
readToken();

const theme = node("theme");
const systemLight = matchMedia("(prefers-color-scheme: light)");
const themeKey = "efc.gc.theme";
function applyTheme() {
  document.documentElement.dataset.theme = theme.value === "auto"
    ? (systemLight.matches ? "light" : "dark") : theme.value;
}
try {
  const saved = localStorage.getItem(themeKey);
  if (saved === "light" || saved === "dark") theme.value = saved;
} catch { /* Storage may be disabled. */ }
theme.addEventListener("change", () => {
  applyTheme();
  try { localStorage.setItem(themeKey, theme.value); } catch { /* Session only. */ }
});
systemLight.addEventListener("change", applyTheme);
applyTheme();
