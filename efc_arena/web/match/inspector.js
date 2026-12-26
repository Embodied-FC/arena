const $ = id => document.getElementById(id);
const pilots = {
  human: "真人", behavior_tree: "行为树", llm_agent: "Agent",
  rl_policy: "RL 策略", scripted: "脚本",
};
const externalStates = {
  connecting: "接入中", ready: "已就绪", active: "执行中", hold: "等待有效指令", disconnected: "连接已断开",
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

export function makeInspector(onSelect) {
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
    for (const [robotId, team] of Object.entries(data.teams)) {
      const list = groups.get(team);
      const button = document.createElement("button");
      const number = document.createElement("b");
      const info = document.createElement("span");
      const owner = document.createElement("strong");
      const activity = document.createElement("small");
      button.type = "button";

      number.textContent = data.player_numbers[robotId];
      info.append(owner, activity);
      button.append(number, info);
      button.onclick = () => {
        if (selected === robotId) return;
        selected = robotId;
        update(snapshot);
        onSelect?.();
      };
      list.append(button);
      rows.set(robotId, { button, owner, activity, label: `${list.firstChild.textContent} ${number.textContent} 号` });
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
    if (!rows.has(selected)) selected = Object.keys(info).find(robotId => connected(info[robotId])) || rows.keys().next().value;
    const controllers = Object.values(info);
    const alerts = controllers.filter(view => ["hold", "disconnected"].includes(view.external_status)).length;
    text("occupied", `${controllers.filter(connected).length} / ${rows.size} 已接入${alerts ? ` · ${alerts} 席异常` : ""}`);
    for (const [robotId, row] of rows) {
      const view = info[robotId];
      const executing = view.frame?.executing;
      const penalized = Object.hasOwn(data.penalties, robotId);
      row.button.setAttribute("aria-pressed", String(robotId === selected));
      row.button.dataset.penalized = String(penalized);
      row.button.dataset.status = view.external_status || "";
      const external = externalStates[view.external_status];
      const label = view.pilot?.source === "pilot" ? view.pilot.display_name : controller(view);
      row.button.setAttribute("aria-label", [row.label, controller(view), external].filter(Boolean).join(" · "));
      if (row.owner.textContent !== label) row.owner.textContent = label;
      const action = executing ? skillName(executing.skill) : external || "待采样";
      const act = penalized ? `判罚中 · ${action}` : action;
      if (row.activity.textContent !== act) row.activity.textContent = act;
    }

    const view = info[selected];
    const { observation, executing, receipt, requested, step_receipt: stepReceipt } = view.frame || {};
    const { ball, players, self } = observation || {};
    const penalty = Object.hasOwn(data.penalties, selected) ? data.penalties[selected] : null;
    const removal = data.removals?.[selected];
    text("robot-title", rows.get(selected).label);
    text("robot-key", `${selected} · ${view.profile}`);
    text("robot-pilot", controller(view));
    text("robot-pilot-id", externalStates[view.external_status] || (view.pilot
      ? [...new Set([view.pilot.display_name, view.pilot.pilot_id, view.pilot.source === "autopilot" ? view.autopilot : null].filter(Boolean))].join(" · ")
      : view.autopilot === "none" ? "" : `待补位 · ${view.autopilot}`));
    text("robot-permission", removal?.state === "waiting_for_placement" ? "失能判罚 · 等待可用场边位置"
      : removal?.state === "waiting_for_timer" ? "失能判罚 · 等待开始罚时"
      : removal?.state === "serving" ? `场边判罚 · ${removal.remaining_s} 秒`
      : removal?.state === "returning" && view.can_act ? "已获准自行回场"
      : penalty ? `判罚中${penalty === "manual" ? "" : ` · ${penalty}`}`
      : view.external_status && ["initial", "ready", "set"].includes(data.phase) ? "等待开球"
      : view.can_act ? "可行动" : data.paused ? "比赛暂停" : "限制行动");
    $("penalty").dataset.action = penalty ? "unpenalize" : "penalize";
    $("penalty").querySelector("span").textContent = penalty ? "解除判罚" : "判罚";
    for (const id of ["request-detail", "skill-detail", "observation-heading", "robot-observation", "raw-details"]) {
      $(id).hidden = Boolean(view.external_status && !view.frame);
    }
    text("robot-request", requested ? `${skillName(requested.skill)} #${requested.seq}` : "无");
    text("robot-params", requested && requested.params === null ? "参数不可显示"
      : Object.keys(requested?.params || {}).length ? JSON.stringify(requested.params) : "");
    const result = stepReceipt ?? receipt;
    const gated = executing?.issuer === "rule_gate" && result?.seq === executing.seq &&
      result.phase === "rejected" && result.reason?.startsWith("motion_blocked:");
    text("robot-skill", executing ? `${skillName(executing.skill)}${gated ? " · 比赛规则" : ""}` : "—");
    text("robot-executing", Object.keys(executing?.params || {}).length ? JSON.stringify(executing.params) : "");
    text("robot-receipt", result
      ? [`${skillName(result.skill)} #${result.seq}`, phases[result.phase] || result.phase, result.reason].filter(Boolean).join(" · ")
      : "");
    text("robot-sample", observation ? `仿真 ${fmt(observation.sim_time_s)} s` : "等待采样");
    text("robot-ball", !ball ? "—" : ball.visible ? `${fmt(ball.x)} / ${fmt(ball.y)} m` : "不可见");
    text("robot-ball-source", ball?.visible ? `${ballSources[ball.source] || ball.source} · ${fmt(ball.age_s)} s 前` : "");
    text("robot-body", !self ? "—" : self.fallen ? "倒地" : "未倒地");
    text("robot-pose", self?.x == null ? "" : `全场 ${fmt(self.x)} / ${fmt(self.y)} m · ${fmt(self.yaw * 180 / Math.PI, 0)}°`);
    const visible = players?.filter(player => player.visible);
    text("robot-visible", !visible ? "—" : visible.length
      ? visible.map(player => rows.get(player.robot_id)?.label || player.robot_id).join("、")
      : "无");
    if ($("raw-details").open) text("robot-json", observation ? JSON.stringify(observation, null, 2) : "—");
  }
  $("raw-details").ontoggle = () => update(snapshot);
  return {
    update,
    get robotId() { return selected; },
    get label() { return rows.get(selected)?.label; },
  };
}
