import { ballDistance, bytes64, fitCanvas, frameAt, hasSight, matchEvents, observedObjects, replayBoard, validateRecording, visibleRobots } from "./analysis-field.js";
import { replayFeatures, telemetryPanel } from "./analysis-telemetry.js";
import { attackDirection, replayOrientation } from "../layers/field.js";
import { replaySnapshot } from "../layers/sources/replay.js";
import { mountLayerPanel } from "./layer-panel.js";

const $ = id => document.getElementById(id);
const labels = ["蓝", "红"];
const pad = value => String(value).padStart(2, "0");
const clock = t => [Math.floor(t / 60), Math.floor(t % 60)].map(pad).join(":");
const stamp = t => {
  const hundredths = Math.max(0, Math.round(t * 100));
  return `${clock(Math.floor(hundredths / 100))}.${pad(hundredths % 100)}`;
};
const layers = {local: false};
const roster = new Map();
let data, frames, robotId, events, features;
let index = 0, playing = false, cursor = 0, last = 0, revision = 0;
let scene, spatial = false, loading, pinned, layersActive = false;
const board = replayBoard($("board"), select, paint, pinPoint);
const layerPanel = mountLayerPanel($("layer-panel"), paint);
const debug = telemetryPanel($("debug-panel"), $("debug-details"), $("debug-values"), $("debug-empty"), paint);
const title = id => `${labels[data.teams[id] - 1]}${data.numbers[id]}`;
const duration = () => frames.at(-1).t;
const physicalSteps = () => spatial && scene && !layers.local;

function display(id, value) {
  if ($(id).textContent !== value) $(id).textContent = value;
}
function showField(id, value) {
  $(id).parentElement.hidden = !value;
  display(id, value);
}
function pinPoint(point) {
  if (!layers.canPin || !Array.isArray(point) || point.length !== 2 || !point.every(Number.isFinite) ||
      Math.abs(point[0]) > data.field.length/2 || Math.abs(point[1]) > data.field.width/2) return;
  setPlaying(false);
  pinned = point.slice(0, 2);
  paint();
}
function openLayerPanel(open) {
  $("layers-popover").hidden = !open;
  $("layer-toggle").setAttribute("aria-expanded", String(open));
  layersActive ||= open;
  paint();
}
function paintLayers(player) {
  const {local} = layers;
  layers.surface = layersActive ? layerPanel.render({
    snapshot: replaySnapshot(data, index),
    context: data, plugin: data.analysis_plugin, recording: data, features, index, robotId, player,
    telemetry: player.telemetry, telemetryTime: player.telemetry_sim_time,
    point: pinned, local, paused: !playing,
  }) : null;
  layers.canPin = !local && Boolean(layers.surface);
  $("unpin").hidden = local || !pinned;
}
function select(id) {
  if (id === robotId) return;
  robotId = id;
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
  try {
    return scene.draw(index, cursor, robotId, layers, $("camera").value, redraw);
  } catch {
    fallback();
  }
}
function showSample(frame, sample) {
  const t = sample?.sim_time ?? frame.t, next = frames[index+1];
  const fraction = next ? (t-frame.t)/(next.t-frame.t) : 0;
  $("seek").value = index + fraction;
  $("seek").setAttribute("aria-valuetext", stamp(t));
  display("time", `${stamp(t)} / ${stamp(duration())}`);
  const player = frame.players[robotId];
  debug.show(robotId, features.privateData.has(robotId), player, sample?.gait);
}

function paint() {
  if (!frames?.length) return;
  const frame = frames[index], p = frame.players[robotId];
  layers.geometricSeat = features.geometricSeats.has(robotId);
  layers.observation = observedObjects(p, data.teams[robotId], frame);
  layers.attackDirection = attackDirection(replayOrientation(data, frame));
  $("board").setAttribute("aria-label", `球场回放，${layers.attackDirection > 0 ? "蓝" : "红"}方从左向右进攻`);
  paintLayers(p);
  $("seek").step = physicalSteps() ? "any" : "1";
  const sample = drawScene(true);
  if (!spatial) board(data, frame, robotId, layers);
  showSample(frame, sample);
  display("clock", clock(Number.isFinite(frame.clock_s) ? frame.clock_s : Math.max(0, frame.t)));
  display("blue-score", String(frame.score[0]));
  display("red-score", String(frame.score[1]));
  display("origin", [1, 2].includes(frame.half) ? `第 ${frame.half} 半场` : "比赛回放");
  $("prev").disabled = !events.some(event => event.i < index);
  $("next").disabled = !events.some(event => event.i > index);
  $("event").selectedIndex = 1 + events.findIndex(event => event.i === index);
  display("sample", `第 ${index+1} 帧 · ${stamp(frame.t)}`);
  for (const [id, button] of roster) {
    const selected = id === robotId, player = frame.players[id];
    button.setAttribute("aria-pressed", String(selected));
    const state = !selected && layers.local ? "" : player.upright === false ? "倒地" : player.can_act === false ? "受限" : "";
    button.lastChild.textContent = state;
    button.setAttribute("aria-label", [title(id) + "号", state].filter(Boolean).join(" · "));
  }
  display("robot-id", `${title(robotId)} 号`);
  display("robot-key", robotId);
  showField("body-state", p.upright === false ? "倒地" : p.upright === true ? "未倒地" : "");
  showField("permission", p.can_act === false ? "限制行动" : p.can_act === true ? "可行动" : "");
  const distance = layers.local ? null : ballDistance(p, frame.ball);
  showField("player-distance", distance == null ? "" : `${distance.toFixed(2)} m`);
  const sight = layers.observation;
  if (sight) {
    const rivals = sight.robots.filter(robot => robot.opponent).length;
    const teammates = sight.robots.length - rivals;
    showField("seen", [sight.ball && "球", teammates && `队友 × ${teammates}`, rivals && `对手 × ${rivals}`]
      .filter(Boolean).join("、") || "未检测到球或球员");
  } else showField("seen", hasSight(p) && !layers.geometricSeat ?
    [p.sees_ball && "球", ...visibleRobots(p).map(title)].filter(Boolean).join("、") || "未记录检测目标" :
    layers.local ? "此帧无观测" : "");
  showField("sensor-time", sight ? `${sight.sampleTime.toFixed(2)} s` : "");
}

function setPlaying(value) {
  const changed = playing !== value;
  playing = value;
  last = 0;
  const btn = $("play");
  btn.title = value ? "暂停" : "播放";
  btn.setAttribute("aria-label", btn.title);
  btn.firstElementChild.hidden = value;
  btn.lastElementChild.hidden = !value;
  if (value && index === frames.length-1) seekTo(0);
  else if (changed && frames?.length && layersActive) paint();
}
function seekTo(i) {
  const base = Math.floor(i), frame = frames[base], next = frames[base+1];
  const fraction = i - base;
  cursor = frame.t;
  if (fraction && physicalSteps() && next?.generation === frame.generation) {
    const dt = data.scene.dt;
    cursor += Math.round(fraction * (next.t - frame.t) / dt) * dt;
  }
  index = frameAt(frames, cursor);
  paint();
}
function stepFrame(direction) {
  setPlaying(false);
  const neighbor = frames[index + direction];
  if (physicalSteps() && (direction < 0 && cursor > frames[index].t + 1e-6 ||
                          neighbor?.generation === frames[index].generation)) {
    const dt = data.scene.dt;
    // Packed poses are aligned to the end of their block, even if t is offset from physics time.
    const anchor = direction > 0 || cursor > frames[index].t + 1e-6 ? frames[index+1].t : frames[index].t;
    const t = anchor + (Math.floor((cursor - anchor + 1e-6) / dt) + direction) * dt;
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
    else {
      const sample = drawScene(false);
      if (sample) showSample(frames[index], sample);
    }
    if (cursor >= duration()) setPlaying(false);
  }
  requestAnimationFrame(tick);
}
function jump(event) {
  if (!event) return;
  setPlaying(false);
  seekTo(event.i);
}
function markers() {
  if (!frames?.length || $("ticks").hidden) return;
  const {ctx,w,h} = fitCanvas($("ticks"));
  for (const event of events) {
    ctx.fillStyle = event.score ? "#d5ff70" : "#8ac4ff";
    ctx.fillRect((w - 2) * event.i / Math.max(1, frames.length - 1), 0, 2, h);
  }
}
function eventMenu() {
  events = matchEvents(frames);
  for (const id of ["event", "prev", "next", "ticks"]) $(id).hidden = !events.length;
  $("event").replaceChildren(new Option(`比赛变化 · ${events.length}`, ""), ...events.map((event, k) => {
    const frame = frames[event.i];
    const labels = [event.score && `比分 ${frame.score.join(" : ")}`,
      event.half && `第 ${frame.half} 半场`, event.generation && "场景重置"].filter(Boolean);
    return new Option(`${stamp(frame.t)}　${labels.join(" · ")}`, k);
  }));
  markers();
}
function setScope(local, redraw = true) {
  layers.local = local;
  $("local").setAttribute("aria-pressed", String(local));
  $("global").setAttribute("aria-pressed", String(!local));
  if (local) pinned = null;
  $("view-key").hidden = !features?.sight;
  if (redraw) paint();
}
function install(recording) {
  recording = validateRecording(recording);
  const firstRecording = !data;
  releaseScene();
  debug.reset();
  layerPanel.reset();
  layersActive = !$("layers-popover").hidden;
  data = recording;
  frames = data.frames;
  features = replayFeatures(frames);
  pinned = null;
  const robotIds = Object.keys(data.teams).sort((a,b) => data.teams[a]-data.teams[b] || data.numbers[a]-data.numbers[b]);
  if (!robotIds.includes(robotId)) robotId = robotIds[0];
  index = 0;
  cursor = frames[0].t;
  roster.clear();
  for (const id of robotIds) {
    const btn = document.createElement("button");
    btn.style.setProperty("--side", data.teams[id] === 1 ? "var(--blue)" : "var(--red)");
    btn.append(title(id), document.createElement("small"));
    btn.onclick = () => select(id);
    roster.set(id, btn);
  }
  $("players").replaceChildren(...roster.values());
  $("scope").hidden = !features.sight;
  $("camera").value = data.field.length > 20 ? "auto" : "follow";
  $("seek").max = frames.length - 1;
  $("play").disabled = frames.length < 2;
  let initialMode;
  if (firstRecording) {
    const link = new URLSearchParams(window.analysisFocus);
    for (const [key, value] of new URLSearchParams(location.search)) link.set(key, value);
    for (const [key, value] of new URLSearchParams(location.hash.slice(1))) link.set(key, value);
    const heat = link.get("heat"), modes = data.analysis_plugin?.manifest?.layers;
    if (heat && Array.isArray(modes) && modes.some(layer => layer?.id === heat)) initialMode = heat;
    const camera = link.get("camera");
    if (Array.from($("camera").options).some(option => option.value === camera)) $("camera").value = camera;
    if (robotIds.includes(link.get("robot_id"))) robotId = link.get("robot_id");
    if (link.has("t") && Number.isFinite(Number(link.get("t")))) {
      cursor = Math.max(frames[0].t, Math.min(duration(), Number(link.get("t"))));
      index = frameAt(frames, cursor);
    }
  }
  const rig = data.scene;
  const available = Number.isFinite(rig?.dt) && rig.dt > 0 &&
    (rig.lens || robotIds.every(id => typeof rig.rigs?.[id] === "string")) && Array.isArray(rig.robot_ids) &&
    robotIds.length === rig.robot_ids.length && robotIds.every(id => rig.robot_ids.includes(id)) &&
    frames.every(f => typeof f.motion === "string");
  $("spatial").disabled = !available;
  $("spatial").title = available ? "三维球场" : "该录像没有关节姿态";
  document.querySelector("main").hidden = false;
  $("status").hidden = true;
  eventMenu();
  if (initialMode) {
    layersActive = true;
    layerPanel.selectMode(initialMode);
  }
  setScope(features.sight && layers.local, false);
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
  display("status", "正在载入比赛录像");
  try {
    let recording;
    if (file) recording = await readArchive(file);
    else if (window.analysisArchive) {
      const bytes = bytes64(window.analysisArchive);
      recording = await readArchive(new Blob([bytes]));
    } else {
      const access = sessionStorage.getItem("touchline-referee");
      if (!access) throw Error("请从已授权的裁判台进入，或打开本地 analysis.json.gz");
      const response = await fetch("/api/referee/analysis", {headers: {Authorization:`Bearer ${access}`}, cache: "no-store"});
      if (!response.ok) throw Error(response.status === 403 ? "裁判权限已失效" : "当前比赛没有录像");
      recording = await response.json();
    }
    if (token === revision) install(recording);
  } catch (e) {
    if (token === revision) {
      $("status").hidden = false;
      display("status", e instanceof SyntaxError ? "无法解析录像文件" : e.message);
    }
  }
}

$("global").onclick = () => setScope(false);
$("local").onclick = () => setScope(true);
$("layer-toggle").onclick = () => openLayerPanel($("layers-popover").hidden);
$("unpin").onclick = () => { pinned = null; paint(); };
$("play").onclick = () => setPlaying(!playing);
$("flat").onclick = () => changeView(false);
$("spatial").onclick = () => changeView(true);
$("camera").onchange = () => drawScene(true);
$("seek").oninput = () => { setPlaying(false); seekTo($("seek").valueAsNumber); };
$("prev").onclick = () => jump(events.findLast(event => event.i < index));
$("next").onclick = () => jump(events.find(event => event.i > index));
$("event").onchange = () => jump(events[$("event").selectedIndex-1]);
$("file").onchange = e => {
  if (e.target.files.length) load(e.target.files[0]);
  e.target.value = "";
};
$("refresh").onclick = () => load();
$("back").hidden = $("refresh").hidden = Boolean(window.analysisArchive);
document.addEventListener("visibilitychange", () => {
  last = 0;
  if (document.hidden) layerPanel.suspend();
  else paint();
});
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && !$("layers-popover").hidden) {
    openLayerPanel(false);
    $("layer-toggle").focus();
    return;
  }
  if (!frames || e.altKey || e.ctrlKey || e.metaKey || e.target.closest("#layers-popover,select,input:not(#seek)")) return;
  if (e.code === "Space" && !e.target.closest("button,summary") && frames.length > 1) setPlaying(!playing);
  else if (e.key === "ArrowLeft" || e.key === "ArrowRight") stepFrame(e.key === "ArrowLeft" ? -1 : 1);
  else return;
  e.preventDefault();
});
new ResizeObserver(() => { paint(); markers(); }).observe($("surface"));
requestAnimationFrame(tick);
load();
