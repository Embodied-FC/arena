import { attackEvents, bytes64, commandsFor, compareForecast, fitCanvas, frameAt, oppositionEvents, paceEvents, replayFocus, tacticalBoard } from "./analysis-field.js";
import { attackDirection, heatRenderer, replayOrientation } from "./analysis-heat.js";

const $ = id => document.getElementById(id);
const names = {
  press: "主抢", carry: "带球", pass: "传球", shoot: "射门", clear: "解围", support: "接应",
  cover: "补防", keeper: "守门", receive: "接球", search: "找球", unavailable: "暂不可用",
  idle: "待命", bid: "主抢", through: "打身后",
};
const reasons = {
  chosen: "采用", reserved: "队友正在控球", retained: "保留球权", slower: "到球更慢", keeper_zone: "门将留守",
  shot_range: "已进入射程", clearance: "优先解围", range: "传距不合适", gain: "推进不足",
  blocked: "线路被封", pressure: "对手逼近", intercept: "可被截断", low_value: "收益不足",
  better_pass: "另有更优传球", better_lane: "另有更优线路", carry: "优先带球", pass: "优先传球",
  shooting: "出脚执行中", occlusion: "短暂遮挡", no_camera: "无相机球位", unsupported: "技能不可用",
  denied: "执行已中止", stalled: "带球停滞", sideline: "接近边线", turn: "转向过大",
  backward: "偏离进攻方向", endline: "接近底线", no_lane: "没有可行线路", fallback: "备用出脚",
  too_far: "超出射程", tie: "同分按号码", lost_ball: "无可用球位", receiving: "收到邀约",
  recovering: "等待起身", station: "回到职责区", approaching: "接近球", pursuing: "追踪估计球位",
  outlet: "近端出球点", screen: "保护主抢身后", mark: "区域盯防", break_line: "穿过前压防线",
  unmark: "摆脱接应", cut_lane: "封堵传球线", recycle: "受压回做", shield: "侧向护球",
  deferred: "先带再判断", override: "改选传球", alternative: "备选",
  motor_prepare: "调整接球步态", motor_trap: "预判停球", motor_shield: "抢先护球",
  keep_right: "向右错开", yield: "让行", brake: "减速避让", first_touch: "处理第一脚",
};
const sources = {camera: "相机", radio: "队报", memory: "记忆", unknown: "未知"};
const labels = ["蓝", "红"];
const num = v => Number.isFinite(v) ? (Math.abs(v) < .005 ? "0.00" : v.toFixed(2)) : "无";
const coords = xy => xy ? `${num(xy[0])}, ${num(xy[1])}` : "无";
const clock = t => [Math.floor(t / 60), Math.floor(t % 60)].map(v => String(v).padStart(2,"0")).join(":");
const stamp = t => `${clock(t)}.${String(Math.round(t * 100) % 100).padStart(2,"0")}`;
const layers = {local: false, gait: true, heat: true, sight: true, routes: true, forecast: true};
const roster = new Map();
let data, frames, seat, eventGroups, events, index = 0, playing = false, cursor = 0, last = 0, revision = 0;
let scene, spatial = false, loading, preview;
const board = tacticalBoard($("board"), select, paint, pinPoint);
const renderHeat = heatRenderer(), layerButtons = Object.keys(layers);
let pinned, misses = [], blueRight;
const title = id => `${labels[data.teams[id] - 1]}${data.numbers[id]}`;
const duration = () => frames.at(-1).t;
const controlSteps = () => spatial && !layers.local;

function display(id, value) {
  if ($(id).textContent !== value) $(id).textContent = value;
}
function pinPoint(point) {
  if (!layers.surface || layers.local || !point ||
      Math.abs(point[0]) > data.field.length/2 || Math.abs(point[1]) > data.field.width/2) return;
  setPlaying(false);
  pinned = point;
  paint();
}
function attackLabels(frame) {
  const right = attackDirection(replayOrientation(data, frame)) > 0;
  if (right === blueRight) return;
  blueRight = right;
  $("heat-side").options[1].text = right ? "蓝攻 →" : "← 蓝攻";
  $("heat-side").options[2].text = right ? "← 红攻" : "红攻 →";
  $("board").setAttribute("aria-label", `战术球场，${right ? "蓝" : "红"}方从左向右进攻`);
}
function heatPanel() {
  const show = layers.heat && !layers.local;
  $("heat-panel").hidden = !show;
  if (!show) { layers.surface = null; return; }
  const mode = $("heat-mode").value, control = mode === "control";
  const side = Number($("heat-side").value) || data.teams[seat];
  const heat = layers.surface = renderHeat(data,index,side,mode);
  const {frame,model,peak,reason} = heat;
  const team = $("heat-side").options[side].text;
  $("heat-panel").dataset.mode = mode;
  $("heat-side").hidden = control || mode === "transition";
  const auto = $("heat-side").options[0], label = `随席 · ${data.teams[seat] === 1 ? "蓝" : "红"}`;
  if (auto.text !== label) auto.text = label;
  $("heat-scale").firstElementChild.textContent = control ? "蓝先到" : "0";
  $("heat-scale").lastElementChild.textContent = control ? "红先到" : mode === "opportunity" ? "0.05+" : "1";
  $("heat-scale").title = {
    control:"双方最早到点时间差，颜色在 1.33 秒饱和",
    receive:"去掉近球传出者，比较接应者、对手和球到达落点的时间",
    lane:"起脚与途中三处的拦截风险，越亮越安全",
    transition:`不同球员间的球位移权重，尺度 ${num(model.sigma)} m`,
    threat:"按距门距离和可见门角估算，不是进球率",
    opportunity:"接应 × 线路 × 转移 × 威胁，固定对数色阶，不是概率",
  }[mode];
  const point = pinned || (control || mode === "transition" ? frame.ball : peak);
  heat.marker = pinned || (point === peak ? peak : null);
  const plan = frame.players[seat].decision;
  $("pin-target").hidden = Boolean(pinned || !["pass","through"].includes(plan?.intent) ||
    !plan.target || (!["control","transition"].includes(mode) && side !== data.teams[seat]));
  $("unpin").hidden = !pinned;
  $("factors").hidden = mode !== "opportunity";
  if (!$("factors").hidden) {
    for (const [i,key] of ["receive","lane","transition","threat"].entries()) {
      $("factors").children[i].firstElementChild.textContent = !point || reason ? "无" : model.value(key,...point).toFixed(3);
    }
  }
  const lead = control ? "" : mode === "transition" ? `尺度 ${num(model.sigma)} m`
    : mode === "threat" || !model.sender ? team : `假设 ${title(model.sender)} 传出`;
  if (reason || !point) {
    display("heat-origin", lead);
    display("heat-value", reason || "无球位");
    return;
  }
  const v = model.value(mode, ...point);
  const where = pinned ? `定点 ${point[0].toFixed(1)}, ${point[1].toFixed(1)} m` :
    point === frame.ball ? "球位" : "峰值";
  display("heat-origin", [lead,where].filter(Boolean).join(" · "));
  display("heat-value", control ? `${Math.abs(v)<.005 ? "同时" : v>0 ? "蓝快" : "红快"} ${num(Math.abs(v))} s`
    : `${v > 0 && v < .0005 ? "<0.001" : v.toFixed(3)} 分`);
}
function touchStudy() {
  const study = data.touchStudy;
  $("touch-study").hidden = !study || layers.local;
  if (!study || layers.local) return;
  const sample = study.predictions[index];
  const bars = $("touch-bars");
  bars.hidden = !sample;
  $("touch-miss").disabled = !misses.length || index >= misses.at(-1);
  $("touch-result").dataset.miss = String(Boolean(sample && missed(sample)));
  if (!sample) {
    display("touch-result","重开或无完整窗口");
    return;
  }
  for (const [i,k] of [1,0,2].entries()) {
    const percent = `${(100*sample.p[k]).toFixed(1)}%`, bar = bars.children[i];
    bar.style.setProperty("--share",percent);
    bar.firstElementChild.textContent = percent;
  }
  const outcome = sample.actual ? `${title(sample.seat)} · ${stamp(sample.at)}` : "无新事件";
  display("touch-result",`${missed(sample) ? "误判" : "命中"} · 实测 ${outcome}`);
}
function missed(row) {
  return row.p.indexOf(Math.max(...row.p)) !== row.actual;
}
function select(id) {
  seat = id;
  if (layers.local) eventMenu();
  paint();
}
function viewControls() {
  $("flat").setAttribute("aria-pressed", String(!spatial));
  $("spatial").setAttribute("aria-pressed", String(spatial));
  $("spatial-view").hidden = $("camera").hidden = !spatial;
  $("board").hidden = spatial;
  $("scene-status").hidden = !spatial || Boolean(scene);
  display("scene-status", "正在载入三维球场");
}
function releaseScene() {
  scene?.dispose();
  loading = scene = null;
  $("spatial-view").replaceChildren();
}
function fallback() {
  releaseScene();
  changeView(false);
  display("scene-status", "三维球场不可用，已切回 2D");
  $("scene-status").hidden = false;
}
async function changeView(value) {
  spatial = value;
  viewControls();
  paint();
  if (!spatial || scene || loading) return;
  const host = loading = document.createElement("div");
  $("spatial-view").replaceChildren(host);
  const failed = () => { if (host.isConnected) fallback(); };
  try {
    const {createScene} = await import("./analysis-3d.js");
    if (host !== loading) return;
    const view = await createScene(host, data, select, () => drawScene(true), failed, pinPoint);
    if (host !== loading) { view.dispose(); return; }
    loading = null;
    scene = view;
    viewControls();
    paint();
  } catch {
    failed();
  }
}
function drawScene(redraw) {
  if (!spatial || !scene) return;
  const result = layers.local ? null : compareForecast(frames, index, seat);
  try {
    const tick = scene.draw(index, cursor, seat, layers, result, $("camera").value, preview, names, redraw);
    if (tick) showCommands(tick.commands, tick.t);
  } catch {
    fallback();
  }
}
function showPreview(c) {
  setPlaying(false);
  preview = preview === c ? null : c;
  if (preview && !layers.routes) {
    layers.routes = true;
    updateLayers();
  } else paint();
  if (preview && $("surface").getBoundingClientRect().top < 0)
    $("surface").scrollIntoView({block:"center"});
}
function candidateLabel(c) {
  const label = names[c.kind] || c.kind;
  if (c.tactical && c.peer) return `${c.gain < 0 ? "回做·" : ""}${c.lead ? "前送" : "脚下"} ${title(c.peer)}`;
  if (c.tactical && c.kind === "carry") return Math.abs(c.turn) < .01 ? "直带" : c.turn > 0 ? "向左带" : "向右带";
  if (c.peer) return `${label} ${title(c.peer)}`;
  if (c.kind === "carry" && c.offset != null) {
    const deg = Math.round(c.offset * 180 / Math.PI);
    return `${label} ${deg > 0 ? "+" : ""}${deg}°`;
  }
  if (c.kind === "shoot" && c.target) return `${label} ${c.target[1] > 0 ? "上角" : c.target[1] < 0 ? "下角" : "中路"}`;
  return label;
}
function options(plan) {
  display("choice-time", plan ? `决策 ${stamp(plan.t)}` : "");
  const list = $("candidates");
  const choices = plan?.candidates ?? [];
  display("choice-count", choices.length ? ` · ${choices.length}` : "");
  const group = `${seat}:${plan?.intent}`;
  if (list.dataset.group !== group) {
    list.scrollTop = 0;
    list.dataset.group = group;
  }
  if (!choices.length) {
    const message = document.createElement("small");
    message.textContent = !plan ? "该席没有内部决策记录" : "当前没有候选动作";
    list.replaceChildren(message);
    return;
  }
  // Only the tactical network puts passes and carries on a common scale.
  const rows = choices.slice().sort((a,b) => a.tactical && b.tactical ? b.score-a.score :
    Number(!!b.tactical) - Number(!!a.tactical) ||
    Number(b.kind === plan.intent) - Number(a.kind === plan.intent) || Number(b.chosen) - Number(a.chosen));
  list.replaceChildren(...rows.map(c => {
    const inspect = spatial && !c.chosen && c.target && plan.estimate;
    const row = document.createElement(inspect ? "button" : "div"), label = document.createElement("span");
    if (inspect) {
      row.setAttribute("aria-pressed", String(c === preview));
      row.onclick = () => showPreview(c);
    }
    const score = document.createElement("b"), reason = document.createElement("small");
    row.className = c.chosen ? "option chosen" : "option";
    label.textContent = candidateLabel(c);
    const value = c.tactical && Number.isFinite(c.value) ? c.value : c.score;
    score.textContent = Number.isFinite(value) ? num(value) + (c.kind === "bid" ? " s" : "") : "未评分";
    reason.textContent = reasons[c.reason] || c.reason || (c.chosen ? "采用" : "");
    if (c.chosen && c.explored) reason.textContent = "随机探索";
    const marginName = c.kind === "support" ? "抢位余量" : "拦截余量";
    const margin = Number.isFinite(c.margin) ? `${marginName} ${num(c.margin)} s`
      : c.margin === null ? `${marginName}未知` : "";
    const tacticalLabel = "战术评分";
    row.title = [c.tactical ? tacticalLabel : c.kind === "bid" ? "主抢代价，含在途折扣，越低越好" : "同类线路效用，越高越好",
      c.target ? `目标 ${coords(c.target)} m` : "", margin].filter(Boolean).join(" · ");
    row.append(label, score, reason);
    if (c.tactical) {
      const detail = document.createElement("small"), parts = [tacticalLabel];
      const behavior = {press:"上抢", retreat:"回撤", cut_lane:"封线", mark:"盯人", other:"其他"};
      const percent = p => `${Math.round(100*p)}%`;
      if (Number.isFinite(c.feasible_p)) parts.push(`定向鞋触且未早摔 ${percent(c.feasible_p)}`);
      if (Number.isFinite(c.release_p)) parts.push(`沿目标离脚 1 米 ${percent(c.release_p)}`);
      for (const id of new Set([c.pressure_id, c.lane_id])) {
        const rival = c.opponents?.[id];
        if (!rival) continue;
        const [action, prob] = Object.entries(rival.response).sort((a,b) => b[1]-a[1])[0];
        parts.push(`${title(id)}${rival.pose ? " 有骨架" : ""} ${behavior[action]} ${percent(prob)}`);
      }
      detail.className = "evidence";
      detail.textContent = parts.join(" · ");
      row.append(detail);
    }
    if (c.link) {
      const phase = {scan: "预看接应点", early: "来球前准备出脚", settle: "近身慢球出脚"};
      reason.textContent = c.chosen ? "采用" : "待复查";
      const detail = document.createElement("small");
      detail.className = "evidence";
      detail.textContent = `V5.2 ${phase[c.link.phase] || c.link.phase} · ${margin || "拦截余量未知"}`;
      row.append(detail);
    }
    if (c.reception) {
      const {phase, source, mode} = c.reception;
      const step = {lane: "横移补位", align: "对准来球", take: "第一脚", hold: "接续带球"};
      const detail = document.createElement("small");
      detail.className = "evidence";
      detail.textContent = `V5.1 ${mode === "stop" && phase === "hold" ? "停球" : step[phase] || phase} · ${sources[source] || source}`;
      row.append(detail);
    }
    if (c.handoff) {
      const detail = document.createElement("small");
      detail.className = "evidence";
      detail.textContent = `V3 相对效用 · 走 ${num(c.handoff.walk)} · 带 ${num(c.handoff.carry)} · 出球 ${num(c.handoff.release)}`;
      row.append(detail);
    }
    if (c.avoid) {
      const a = c.avoid, detail = document.createElement("small");
      detail.className = "evidence";
      const via = a.reporter === seat ? "本席目击" : `${title(a.reporter)}队报`;
      detail.textContent = `V4 避让 ${title(a.threat)} · ${via} ${num(a.age)} s 前 · ` +
        `预计 ${num(a.eta)} s 后最接近 · 最小间距 ${num(a.before)} → ≥${num(a.after)} m`;
      row.append(detail);
    }
    if (c.pace?.applied) {
      const a = c.pace, detail = document.createElement("small");
      const via = a.reporter === seat ? "本席目击" : `${title(a.reporter)}队报`;
      const when = a.phase === "hold" ? "持续" : `预计 ${num(a.eta)} s 后最接近`;
      const value = Number.isFinite(a.value) ? ` · 初始减速收益 ${a.value.toFixed(3)}` : "";
      detail.className = "evidence";
      detail.textContent = `V5 ${reasons[a.reason]} ${title(a.threat)} · ${via} ${num(a.age)} s 前 · ${when}${value}`;
      row.append(detail);
    }
    if (c.threat && c.reporter && Number.isFinite(c.age)) {
      const detail = document.createElement("small"), rival = document.createElement("strong");
      detail.className = "evidence";
      rival.className = data.teams[c.threat] === 1 ? "blue" : "red";
      rival.textContent = title(c.threat);
      const via = c.reporter === seat ? "本席目击" : `${title(c.reporter)}队报`;
      if (c.reason === "blocked") detail.append("拦截风险 ");
      detail.append(rival, ` · ${via} ${num(c.age)} s 前${margin ? ` · ${margin}` : ""}`);
      row.append(detail);
    } else if (c.margin === null) {
      const detail = document.createElement("small");
      detail.className = "evidence";
      detail.textContent = margin;
      row.append(detail);
    }
    return row;
  }));
}

function validation(plan, result) {
  display("predicted", coords(plan?.forecast));
  display("actual", coords(result?.xy));
  display("error", result ? `${num(result.error)} m` : plan?.forecast ? "无同段样本" : "无预测");
  const {ctx,w,h} = fitCanvas($("trend"));
  const sample = frames[index], points = [];
  let maximum = 1;
  for (let j = index; j >= 0; j--) {
    const f = frames[j];
    if (sample.t - f.t > 10 || f.generation !== sample.generation ||
        f.players[seat].pilot !== sample.players[seat].pilot) break;
    const v = compareForecast(frames, j, seat);
    if (v) maximum = Math.max(maximum, Math.ceil(v.error));
    points.push([w * (1 - (sample.t - f.t) / 10), v?.error]);
  }
  display("scale", `0 至 ${maximum} m`);
  ctx.lineWidth = 1.8; ctx.strokeStyle = "#ffcf60"; ctx.beginPath();
  let start = true;
  for (const [x,y] of points) {
    if (y == null) { start = true; continue; }
    const top = h - 2 - y * (h-4) / maximum;
    if (start) ctx.moveTo(x, top);
    else ctx.lineTo(x, top);
    start = false;
  }
  ctx.stroke();
}

function showCommands(commands, t) {
  const frame = frames[index];
  for (const [id,button] of roster) {
    const item = frame.players[id], cmd = commands[id];
    const role = !cmd ? "未展示" : cmd.down ? "倒地" : !item.can_act ? "受限" :
      names[item.decision?.intent] || item.decision?.intent || "无记录";
    const action = cmd?.action || "";
    const label = [title(id) + "号", role, action].filter(Boolean).join(" · ");
    if (button.getAttribute("aria-label") !== label) {
      button.firstElementChild.textContent = role;
      button.lastChild.textContent = action;
      button.setAttribute("aria-label", label);
    }
    if (button.lastChild.dataset.gait !== (cmd?.code || "")) button.lastChild.dataset.gait = cmd?.code || "";
    const tooltip = cmd ? [cmd.label, cmd.detail, cmd.state].filter(Boolean).join(" · ") : "";
    if (button.title !== tooltip) button.title = tooltip;
  }
  const active = commands[seat];
  display("skill", active.label);
  display("motion-title", `指令参数 · ${stamp(t)}`);
  display("motion", active.detail);
  $("motion-row").hidden = !active.detail;
  display("body-state", active.state);
  $("body-row").hidden = !active.state;
  const next = frames[index+1];
  const fraction = next ? (t-frame.t)/(next.t-frame.t) : 0;
  $("seek").value = index + fraction;
  $("seek").setAttribute("aria-valuetext", stamp(t));
  display("time", `${stamp(t)} / ${stamp(duration())}`);
}

function paint() {
  if (!frames?.length) return;
  const frame = frames[index], p = frame.players[seat], plan = p.decision;
  attackLabels(frame);
  heatPanel();
  touchStudy();
  $("seek").step = controlSteps() ? "any" : "1";
  const result = layers.local ? null : compareForecast(frames, index, seat);
  if (!spatial || !layers.routes || !plan?.candidates.includes(preview)) preview = null;
  $("preview").hidden = !preview;
  if (preview) $("preview").firstElementChild.textContent =
    [candidateLabel(preview), Number.isFinite(preview.score) ? num(preview.score) : "未评分",
      reasons[preview.reason] || preview.reason].join(" · ");
  if (spatial && scene) drawScene(true);
  else {
    const commands = commandsFor(frame, seat, layers.local);
    showCommands(commands, frame.t);
    if (!spatial) board(data, frame, seat, layers, result, commands);
  }
  display("clock", clock(frame.t));
  display("blue-score", String(frame.score[0]));
  display("red-score", String(frame.score[1]));
  const current = events.findIndex(e => e.i === index && e.seat === seat);
  $("prev").disabled = current >= 0 ? current === 0 : !events.some(e => e.i < index);
  $("next").disabled = current >= 0 ? current === events.length-1 : !events.some(e => e.i >= index);
  $("event").selectedIndex = 1 + current;
  display("sample", `第 ${index+1} 帧 · ${stamp(frame.t)}`);
  for (const [id,button] of roster) {
    button.setAttribute("aria-pressed", String(id === seat));
  }
  display("seat", `${title(seat)} 号`);
  display("controller", p.pilot || "未接入");
  display("intent", plan ? `${names[plan.intent] || plan.intent}${plan.receiver ? ` → ${title(plan.receiver)}` : ""}` : "无记录");
  display("target", coords(plan?.target));
  display("seen", [p.sees_ball && "球", ...p.visible.map(title)].filter(Boolean).join("、") || "无");
  display("memory", plan ? coords(plan.memory) : "无记录");
  display("source", plan ? ((sources[plan.source] || plan.source) + (plan.age_s != null ? ` / ${num(plan.age_s)} s` : "")) : "无记录");
  options(plan);
  if (!layers.local) validation(plan, result);
}

function setPlaying(value) {
  playing = value;
  last = 0;
  const btn = $("play");
  btn.title = value ? "暂停" : "播放";
  btn.setAttribute("aria-label", btn.title);
  btn.firstElementChild.hidden = value;
  btn.lastElementChild.hidden = !value;
  if (value && index === frames.length-1) seekTo(0);
}
function seekTo(i) {
  const base = Math.floor(i), frame = frames[base], next = frames[base+1];
  const fraction = i - base;
  cursor = frame.t;
  if (fraction && controlSteps() && next?.generation === frame.generation) {
    const dt = data.scene.dt;
    cursor += Math.round(fraction * (next.t - frame.t) / dt) * dt;
  }
  index = frameAt(frames, cursor);
  paint();
}
function stepFrame(direction) {
  setPlaying(false);
  const neighbor = frames[index + direction];
  if (controlSteps() && (direction < 0 && cursor > frames[index].t + 1e-6 ||
                         neighbor?.generation === frames[index].generation)) {
    const dt = data.scene.dt;
    const t = (Math.floor((cursor + 1e-6) / dt) + direction) * dt;
    cursor = Math.max(frames[0].t, Math.min(duration(), t));
    index = frameAt(frames, cursor);
    paint();
  } else if (neighbor) seekTo(index + direction);
}
function tick(now) {
  if (playing) {
    if (last) cursor = Math.min(duration(), cursor + (now - last) * Number($("speed").value) / 1000);
    last = now;
    const i = frameAt(frames, cursor);
    if (i !== index) { index = i; paint(); }
    else drawScene(false);
    if (cursor >= duration()) setPlaying(false);
  }
  requestAnimationFrame(tick);
}
function jump(e) {
  if (!e) return;
  setPlaying(false);
  seat = e.seat;
  seekTo(e.i);
}
function stepEvent(direction) {
  const current = $("event").selectedIndex - 1;
  if (current >= 0) jump(events[current + direction]);
  else jump(direction < 0 ? events.findLast(e => e.i < index) : events.find(e => e.i >= index));
}
function markers() {
  if (!frames?.length) return;
  const {ctx,w,h} = fitCanvas($("ticks"));
  for (const e of events) {
    const side = data.teams[e.seat];
    ctx.fillStyle = side === 1 ? "#8ac4ff" : "#ffa09a";
    ctx.fillRect(w * e.i / Math.max(1, frames.length - 1), (side-1) * h/2, 2, h/2);
  }
}
function eventMenu() {
  const mode = $("event-mode"), group = eventGroups[mode.value];
  events = layers.local ? group.filter(e => e.seat === seat) : group;
  $("event").replaceChildren(new Option(`${mode.selectedOptions[0].text}决策 · ${events.length}`, ""),
    ...events.map((e,k) => {
      const label = ["blocked","intercept"].includes(e.kind)
        ? `${e.action === "through" ? "直塞" : "传球"}线路风险` : names[e.kind] || reasons[e.kind];
      const rival = e.threat ? ` ${title(e.threat)}` : "";
      return new Option(`${stamp(e.issued ?? frames[e.i].t)}　${title(e.seat)} ${label}${rival}`, k);
    }));
  $("event").disabled = events.length === 0;
  markers();
}
function updateLayers() {
  for (const name of layerButtons) $(name).setAttribute("aria-pressed", String(layers[name]));
  $("global").setAttribute("aria-pressed", String(!layers.local));
  $("heat").disabled = layers.local;
  $("heat").setAttribute("aria-pressed", String(!layers.local && layers.heat));
  if (layers.local || !layers.heat) pinned = null;
  $("gait-key").hidden = !layers.gait;
  $("view-key").hidden = !layers.sight;
  $("route-key").hidden = !layers.routes;
  $("forecast-key").hidden = !layers.forecast;
  display("forecast-key", layers.local ? "本席预测" : "预测 / 实测");
  $("validation").hidden = layers.local;
  if (frames?.length) eventMenu();
  paint();
}
function indexEvents(seats) {
  eventGroups = {attack: attackEvents(frames, seats), opposition: oppositionEvents(frames, seats),
    pace: paceEvents(frames, seats)};
  for (const option of $("event-mode").options) {
    option.hidden = option.value !== "attack" && !eventGroups[option.value].length;
  }
  $("event-mode").hidden = !eventGroups.opposition.length && !eventGroups.pace.length;
  $("event-mode").value = "attack";
}
function install(recording, study) {
  if (recording?.version !== 1 || !Array.isArray(recording.frames) || !recording.teams ||
      !recording.numbers || !recording.field?.length || !recording.field.width) {
    throw Error("不是可用的 AI 决策录像");
  }
  if (!recording.frames.length) throw Error("还没有开球样本，开球后可更新快照");
  const seats = Object.keys(recording.teams).sort((a,b) =>
    recording.teams[a]-recording.teams[b] || recording.numbers[a]-recording.numbers[b]);
  const point = p => Array.isArray(p) && Number.isFinite(p[0]) && Number.isFinite(p[1]);
  function validPlayer(p) {
    const plan = p?.decision;
    return point(p?.pose) && Number.isFinite(p.pose[2]) && Array.isArray(p.visible) &&
      Array.isArray(p.vision) && p.vision.every(point) &&
      (!plan || (Number.isFinite(plan.t) && Array.isArray(plan.candidates) &&
        plan.candidates.every(c => typeof c?.kind === "string")));
  }
  if (!seats.length || !recording.frames.every((f,i) => f?.players && Number.isFinite(f.t) && Number.isInteger(f.generation) &&
      (!i || f.t > recording.frames[i-1].t) && point(f.score) && (!f.ball || point(f.ball)) &&
      seats.every(id => validPlayer(f.players[id])))) {
    throw Error("录像缺少有效的席位、决策或时间信息");
  }
  const firstRecording = !data;
  releaseScene();
  data = recording;
  data.touchStudy = study;
  pinned = null;
  misses = study ? Object.entries(study.predictions)
    .filter(([,s]) => Number.isInteger(s.t) && missed(s)).map(([i]) => Number(i)) : [];
  frames = data.frames;
  roster.clear();
  for (const id of seats) {
    const btn = document.createElement("button"), role = document.createElement("small");
    btn.style.setProperty("--side", data.teams[id] === 1 ? "var(--blue)" : "var(--red)");
    btn.append(title(id), role, document.createElement("small"));
    btn.onclick = () => select(id);
    roster.set(id, btn);
  }
  $("players").replaceChildren(...roster.values());
  const fullPitch = data.field.type === "fifa_11v11";
  $("camera").value = fullPitch || data.field.type === "2026_beijing_5v5" ? "auto" : "follow";
  indexEvents(seats);
  display("origin", data.origin?.kind === "resimulation" ? "指令重演" :
    data.gait_origin === "resimulation" ? "步态重演" : "战术回放");
  $("seek").max = frames.length - 1;
  $("play").disabled = frames.length < 2;
  document.querySelector("main").hidden = false;
  $("status").hidden = true;
  const opener = fullPitch ? null : replayFocus(frames, eventGroups.attack);
  const kickoff = fullPitch && seats.find(id => frames[0].players[id].sees_ball && frames[0].players[id].can_act);
  seat = opener?.seat || kickoff || seats.find(id => frames[0].players[id].decision) || seats[0];
  index = opener?.i || 0;
  cursor = frames[index].t;
  if (firstRecording) {
    const link = new URLSearchParams(window.analysisFocus);
    for (const [key, value] of new URLSearchParams(location.hash.slice(1))) link.set(key, value);
    for (const [key,id] of [["heat","heat-mode"],["side","heat-side"]]) {
      const value = link.get(key);
      if (Array.from($(id).options).some(o => o.value === value)) $(id).value = value;
    }
    const mode = link.get("events");
    if (Array.from($("event-mode").options).some(o => !o.hidden && o.value === mode)) $("event-mode").value = mode;
    const camera = link.get("camera");
    if (camera && Array.from($("camera").options).some(option => option.value === camera)) {
      $("camera").value = camera;
    }
    if (seats.includes(link.get("seat"))) seat = link.get("seat");
    if (link.has("t") && Number.isFinite(Number(link.get("t")))) {
      cursor = Math.max(frames[0].t, Math.min(duration(), Number(link.get("t"))));
      // The first recorded decision sample can follow a 50 Hz command by up to 80 ms.
      const pulse = mode === "pace" && eventGroups.pace.find(e => e.seat === seat && Math.abs(e.issued-cursor) < 1e-6);
      if (pulse) cursor = frames[pulse.i].t;
      index = frameAt(frames, cursor);
    }
  }
  const rig = data.scene;
  const available = rig?.dt > 0 && rig.lens && Array.isArray(rig.seats) &&
    seats.length === rig.seats.length && seats.every(id => rig.seats.includes(id)) &&
    frames.every(f => typeof f.motion === "string");
  $("spatial").disabled = !available;
  $("spatial").title = available ? "三维球场" : "该录像没有关节姿态";
  eventMenu();
  changeView(Boolean(available));
}

async function readArchive(file) {
  const signature = new Uint8Array(await file.slice(0,2).arrayBuffer());
  if (signature[0] === 31 && signature[1] === 139) {
    return new Response(file.stream().pipeThrough(new DecompressionStream("gzip"))).json();
  }
  return JSON.parse(await file.text());
}
async function load(file) {
  const token = ++revision;
  setPlaying(false);
  $("status").hidden = false;
  display("status", "正在载入决策录像");
  try {
    let recording;
    if (file) recording = await readArchive(file);
    else if (window.analysisArchive) {
      const bytes = bytes64(window.analysisArchive);
      recording = await readArchive(new Blob([bytes]));
    } else {
      const access = sessionStorage.getItem("touchline-referee");
      if (!access) throw Error("请从已授权的裁判台进入，或打开本地 analysis.json.gz");
      const response = await fetch("/api/referee/analysis", {headers: {Authorization:`Bearer ${access}`}});
      if (!response.ok) throw Error(response.status === 403 ? "裁判权限已失效" : "当前比赛没有决策录像");
      recording = await response.json();
    }
    if (token === revision) install(recording, !file && window.analysisArchive ? window.touchStudy : null);
  } catch (e) {
    if (token === revision) {
      $("status").hidden = false;
      display("status", e instanceof SyntaxError ? "无法解析录像文件" : e.message);
    }
  }
}

for (const name of ["global",...layerButtons]) {
  $(name).onclick = () => {
    if (name === "global" || name === "local") layers.local = name === "local";
    else layers[name] = !layers[name];
    updateLayers();
  };
}
$("heat-mode").onchange = $("heat-side").onchange = paint;
$("pin-target").onclick = () => pinPoint(frames[index].players[seat].decision?.target);
$("unpin").onclick = () => { pinned = null; paint(); };
$("touch-miss").onclick = () => {
  const i = misses.find(i => i > index);
  if (i != null) { setPlaying(false); seekTo(i); }
};
$("play").onclick = () => setPlaying(!playing);
$("flat").onclick = () => changeView(false);
$("spatial").onclick = () => changeView(true);
$("preview").onclick = () => showPreview(null);
$("camera").onchange = () => drawScene(true);
$("seek").oninput = () => { setPlaying(false); seekTo($("seek").valueAsNumber); };
$("prev").onclick = () => stepEvent(-1);
$("next").onclick = () => stepEvent(1);
$("event").onchange = () => jump(events[$("event").selectedIndex-1]);
$("event-mode").onchange = () => { eventMenu(); paint(); };
$("file").onchange = e => {
  if (e.target.files.length) load(e.target.files[0]);
  e.target.value = "";
};
$("refresh").onclick = () => load();
$("back").hidden = $("refresh").hidden = Boolean(window.analysisArchive);
document.addEventListener("visibilitychange", () => { last = 0; });
document.addEventListener("keydown", e => {
  if (!frames || e.altKey || e.ctrlKey || e.metaKey || e.target.closest("select,input:not(#seek)")) return;
  if (e.code === "Space" && !e.target.closest("button")) setPlaying(!playing);
  else if (e.key === "ArrowLeft" || e.key === "ArrowRight") stepFrame(e.key === "ArrowLeft" ? -1 : 1);
  else return;
  e.preventDefault();
});
new ResizeObserver(() => { paint(); markers(); }).observe($("surface"));
requestAnimationFrame(tick);
load();
