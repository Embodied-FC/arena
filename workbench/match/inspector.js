import { gaitInfo } from "./analysis-field.js";

const $ = id => document.getElementById(id);
const pilots = {
  human: "真人", behavior_tree: "行为树", llm_agent: "Agent",
  rl_policy: "RL 策略", scripted: "脚本",
};
const externalStates = {
  connecting: "连接中", ready: "就绪", active: "运行中", hold: "保持", disconnected: "已断开",
};
const connected = view => Boolean(view.pilot) ||
  ["ready", "active", "hold"].includes(view.external_status);
const skills = {
  hold: "保持", walk: "行走", chase: "追球", shoot: "出脚", shoot_stream: "连续出脚", head: "转头",
  get_up: "起身", pass: "传球", dribble: "带球", raw_joint: "关节控制",
};
const phases = {
  idle: "空闲", accepted: "已接受", running: "执行中", succeeded: "成功",
  failed: "失败", rejected: "拒绝", preempted: "已打断", expired: "超时",
};
const ballSources = { camera: "相机检测", team_radio: "队友通信", sim_truth: "仿真真值", none: "无来源" };
const intents = {
  press: "主抢", support: "前场接应", cover: "补防", keeper: "守门", receive: "跑位接球",
  pass: "传球", shoot: "射门", carry: "带球推进", clear: "解围", through: "打身后", search: "找球",
  unavailable: "暂不可用", idle: "待命",
};
const sources = { camera: "本机相机", radio: "队友报球", memory: "短时记忆", unknown: "未知" };
const fmt = (n, digits = 2) => Number.isFinite(n) ? n.toFixed(digits) : "—";
const pilotType = pilot => {
  if (!pilot) return "未接入";
  if (pilot.source === "autopilot") return "内置自动驾驶";
  return pilots[pilot.kind] || pilot.kind;
};
const controller = view => view.external_status ? "硬件控制器" :
  view.autopilot === "policy" && view.pilot?.source === "autopilot" ? "外部策略" : pilotType(view.pilot);
const skillName = name => Object.hasOwn(skills, name) ? skills[name] : name;
function text(id, value) {
  const el = $(id);
  if (el.textContent !== value) el.textContent = value;
}

export function makeInspector() {
  const rows = new Map();
  const roster = $("roster");
  let selected, snapshot, rosterKey;

  function build(data) {
    roster.replaceChildren();
    rows.clear();
    const groups = new Map();
    for (const side of [...new Set(Object.values(data.teams))].sort((a, b) => a - b)) {
      const list = document.createElement("div");
      const name = document.createElement("h3");
      list.dataset.side = String(groups.size);
      name.textContent = groups.size === 0 ? "蓝方" : "红方";
      list.append(name);
      roster.append(list);
      groups.set(side, list);
    }
    for (const [seat, team] of Object.entries(data.teams)) {
      const list = groups.get(team);
      const button = document.createElement("button");
      const number = document.createElement("b");
      const info = document.createElement("span");
      const owner = document.createElement("strong");
      const activity = document.createElement("small");
      button.type = "button";
      button.dataset.seat = seat;
      number.textContent = data.player_numbers[seat];
      info.append(owner, activity);
      button.append(number, info);
      button.onclick = () => {
        selected = seat;
        update(snapshot);
      };
      list.append(button);
      rows.set(seat, { button, owner, activity, label: `${list.firstChild.textContent} ${number.textContent} 号` });
    }
  }

  function update(data) {
    snapshot = data;
    const info = data?.inspection;
    $("inspection").hidden = !info;
    if (!info) return;
    const key = JSON.stringify(data.teams);
    if (key !== rosterKey) {
      build(data);
      rosterKey = key;
    }
    if (!rows.has(selected)) selected = Object.keys(info).find(seat => connected(info[seat])) || rows.keys().next().value;
    text("occupied", `${Object.values(info).filter(connected).length} / ${rows.size} 已接入`);
    for (const [seat, row] of rows) {
      const view = info[seat];
      const executing = view.frame?.executing;
      const penalized = Object.hasOwn(data.penalties, seat);
      row.button.setAttribute("aria-pressed", String(seat === selected));
      row.button.dataset.penalized = String(penalized);
      const external = externalStates[view.external_status];
      const label = view.decision ? `AI · ${intents[view.decision.intent] || view.decision.intent}`
        : view.pilot?.source === "pilot" ? view.pilot.display_name : controller(view);
      row.button.setAttribute("aria-label", [row.label, controller(view), external].filter(Boolean).join(" · "));
      if (row.owner.textContent !== label) row.owner.textContent = label;
      const cmd = view.frame?.gait;
      const action = external || (cmd ? gaitInfo(cmd, view.frame.observation.self.yaw).action :
        executing ? skillName(executing.skill) : "待采样");
      const act = penalized ? `判罚中 · ${action}` : action;
      if (row.activity.textContent !== act) row.activity.textContent = act;
    }

    const view = info[selected];
    const { observation, executing, receipt, requested, gait } = view.frame || {};
    const { ball, players, self } = observation || {};
    const penalty = Object.hasOwn(data.penalties, selected) ? data.penalties[selected] : null;
    text("seat-title", rows.get(selected).label);
    text("seat-key", `${selected} · ${view.profile}`);
    text("seat-pilot", controller(view));
    text("seat-pilot-id", externalStates[view.external_status] || (view.pilot
      ? [...new Set([view.pilot.display_name, view.pilot.pilot_id, view.pilot.source === "autopilot" ? view.autopilot : null].filter(Boolean))].join(" · ")
      : view.autopilot === "none" ? "" : `待补位 · ${view.autopilot}`));
    text("seat-permission", penalty ? `判罚中${penalty === "manual" ? "" : ` · ${penalty}`}`
      : view.external_status && ["initial", "ready", "set"].includes(data.phase) ? "等待开球"
      : view.can_act ? "可行动" : data.paused ? "比赛暂停" : "限制行动");
    const plan = view.decision;
    $("tactics").hidden = $("belief").hidden = !plan;
    if (plan) {
      const receiver = plan.receiver ? `给 ${data.player_numbers[plan.receiver]} 号` : "";
      text("seat-intent", `${intents[plan.intent] || plan.intent}${receiver}`);
      text("seat-target", plan.target ? `目标 ${plan.target.map(n => fmt(n, 1)).join(" / ")} m` : "");
      text("seat-source", sources[plan.ball_source] || plan.ball_source);
      const age = plan.age_s == null ? "" : `${fmt(plan.age_s)} s 前`;
      text("seat-inbox", [observation && `${observation.team_radio.length} 份队报`, age].filter(Boolean).join(" · "));
    }
    $("penalty").dataset.action = penalty ? "unpenalize" : "penalize";
    $("penalty").querySelector("span").textContent = penalty ? "解除判罚" : "判罚";
    for (const id of ["request-detail", "skill-detail", "observation-heading", "seat-observation", "raw-details"]) {
      $(id).hidden = Boolean(view.external_status);
    }
    text("seat-request", requested ? `${skillName(requested.skill)} #${requested.seq}` : "无");
    text("seat-params", requested && requested.params === null ? "参数不可显示"
      : Object.keys(requested?.params || {}).length ? JSON.stringify(requested.params) : "");
    const gated = executing?.issuer === "rule_gate" && receipt?.seq === executing.seq
      && receipt.phase === "rejected" && receipt.reason.startsWith("motion_blocked:");
    text("seat-skill", executing ? `${skillName(executing.skill)}${gated ? " · 比赛规则" : ""}` : "—");
    const motion = gait && gaitInfo(gait, self.yaw);
    text("seat-motion", motion ? [motion.detail, motion.state].filter(Boolean).join(" · ") : "");
    text("seat-receipt", receipt
      ? [`${skillName(receipt.skill)} #${receipt.seq}`, phases[receipt.phase], receipt.reason].filter(Boolean).join(" · ")
      : "");
    text("seat-sample", observation ? `仿真 ${fmt(observation.sim_time_s)} s` : "等待采样");
    text("seat-ball", !ball ? "—" : ball.visible ? `${fmt(ball.x)} / ${fmt(ball.y)} m` : "不可见");
    text("seat-ball-source", ball?.visible ? `${ballSources[ball.source] || ball.source} · ${fmt(ball.age_s)} s 前` : "");
    text("seat-body", !self ? "—" : self.fallen ? "倒地" : "未倒地");
    text("seat-pose", self?.x == null ? "" : `全场 ${fmt(self.x)} / ${fmt(self.y)} m · ${fmt(self.yaw * 180 / Math.PI, 0)}°`);
    const visible = players?.filter(player => player.visible);
    text("seat-visible", !visible ? "—" : visible.length
      ? visible.map(player => rows.get(player.seat)?.label || player.seat).join("、")
      : "无");
    if ($("raw-details").open) text("seat-json", observation ? JSON.stringify(observation, null, 2) : "—");
  }
  $("raw-details").ontoggle = () => update(snapshot);
  return {
    update,
    get seat() { return selected; },
    get label() { return rows.get(selected)?.label; },
  };
}
