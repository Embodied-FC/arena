import { makeInspector } from "/match-inspector.js";
import { preferences, settingsCenter } from "/settings.js";
import { presentation } from "/presentation.js";
import { makeFlatScene, mountPlaytest, playtestMode } from "/match-playtest.js";
import { mountLayerPanel } from "/layer-panel.js";
import { mountLayerView } from "/layers/view.js";
import { makeLiveSource } from "/layers/sources/live.js";
import { inspectionSnapshot, poseReplaySnapshot } from "/layers/sources/replay.js";
import { StudioPoseHistory } from "/timeline.js";
import { makeLiveLayers } from "./live-layers.js";

const $ = id => document.getElementById(id);
const url = new URL(location.href);
const route = url.pathname.replace(/\/$/, "");
const referee = route === "/referee";
const studioMode = playtestMode(url);
const studioHistory = studioMode && url.searchParams.get("embed") === "1" &&
    url.searchParams.get("timeline") === "studio" && window.parent !== window ? new StudioPoseHistory() : null;
const watch = route === "/watch" && !studioMode;
const watchFollow = watch ? url.searchParams.get("follow") : null;
const watchEmbedded = watch && url.searchParams.get("embed") === "1";
document.body.classList.toggle("watch-embedded", watchEmbedded);
const inspector = referee ? makeInspector(selectLayersRobot) : null;
const refereeKey = "touchline-referee";
const authKey = studioMode ? "touchline-playtest" : referee ? refereeKey : "touchline-watch";
let headers = {};
let accessDenied = false;
function readAccessLink() {
  const fragment = location.hash.slice(1);
  if (fragment) {
    try { sessionStorage.setItem(authKey, fragment); } catch { /* Embedded storage may be restricted. */ }
    history.replaceState(history.state, "", location.pathname + location.search);
  }
  let token = fragment;
  try {
    token ||= sessionStorage.getItem(authKey) || (!studioMode && !referee && sessionStorage.getItem(refereeKey));
  } catch { /* A fragment still authorizes this instance without storage. */ }
  headers = token ? { Authorization: `Bearer ${token}` } : {};
  revision++;
  effects?.reset();
  resetAnalysisPlugin();
  layers?.reset();
  liveSource?.reset();
  layerView?.reset();
  replay?.reset();
  studioHistory?.clear();
  studioPose = null;
  scene?.retry?.();
  setAccess(false);
  playtest?.signal(false);
  inspector?.update(null);
  if (accessDenied) {
    accessDenied = false;
    void poll();
  }
}
const phases = { initial: "待入场", ready: "准备", set: "待开球", play: "进行中", finished: "已结束" };
const names = {
  goal: "进球", out: "出界", pause: "暂停比赛", resume: "恢复比赛",
  restart: "重新开球", drop_ball: "坠球", throw_in: "界外球", corner: "角球", goal_kick: "球门球", kickoff: "中圈开球",
  indirect_free_kick: "间接任意球",
  start: "开球", new_match: "开新一局", penalize: "判罚", unpenalize: "解除判罚",
  automatic_penalty: "自动判罚", automatic_removal_placed: "场边开始计时",
  automatic_reentry: "获准自行回场", automatic_removal_expired: "半场结束 · 判罚解除",
};
const team = index => ["蓝方", "红方"][index] || "";
const clock = seconds => {
  const t = Math.max(0, Math.floor(seconds));
  return `${String(Math.floor(t / 60)).padStart(2, "0")}:${String(t % 60).padStart(2, "0")}`;
};

let state, scene, online = false, authorized = false, pending = false, revision = 0;
let camera, cameraModes, cameraDefault, sceneRequested = false, eventStamp = "";
let replay, snapshotSink, playtestCamera = "broadcast";
let replaySegment, replayStamp, replayScope;
let analysisAsset, analysisPlugin, analysisRequest;
let analysisRetryAt = 0;
let studioCursor = { mode: "live" }, studioPose, studioReport, studioWait, studioWaitExpired = false;
let watchFollowing = Boolean(watchFollow);
const pitch = document.querySelector(".pitch");
const playtest = studioMode ? mountPlaytest({
  getHeaders: () => headers,
  onFocus: syncCamera,
  onSelect: selectLayersRobot,
  onCursor: studioHistory ? setStudioCursor : undefined,
}) : null;
const liveSource = watchEmbedded || studioHistory ? null : makeLiveSource();
const layers = referee || (studioMode && !studioHistory) ? makeLiveLayers({
  getHeaders: () => headers,
  onChange: () => layerView?.refresh(),
}) : null;
const layerView = !liveSource ? null : mountLayerView({
  field: $("field"),
  getScene: () => scene?.status === "error" ? null : scene,
  makeFlat: canvas => makeFlatScene(canvas, playtest),
  inspectPose(live, pose) {
    const snapshot = inspectionSnapshot(live.snapshot, pose);
    return snapshot && {snapshot, map: fieldMap(snapshot, true)};
  },
  pauseReplay: () => replay?.pause(),
  makePanel: mountLayerPanel,
  getPlugin: () => analysisPlugin,
  getDebug: (playback, frame) => {
    if (!layers) return {privateAccess: false};
    // The selected seat also scopes public facts when private telemetry is off.
    const robotId = layersRobot();
    const sample = layers.read(playback, frame);
    return sample.robotId === robotId ? sample
      : {robotId, epoch: sample.epoch, privateAccess: sample.privateAccess};
  },
  onDebugDemand: active => layers?.setPolling(Boolean(active)),
});

function layersRobot() { return (referee ? inspector.robotId : $("playtest-player").value) || null; }
function selectLayersRobot() {
  layers?.select(layersRobot());
  layerView?.refresh();
}
function resetAnalysisPlugin() {
  analysisRequest?.abort();
  analysisAsset = analysisPlugin = analysisRequest = undefined;
  analysisRetryAt = 0;
  $("analysis-status").hidden = true;
}
function updateAnalysisPlugin(asset) {
  if (asset !== analysisAsset) resetAnalysisPlugin();
  if (!asset || !layerView || analysisPlugin || analysisRequest || performance.now() < analysisRetryAt) return;
  analysisAsset = asset;
  const status = $("analysis-status");
  status.hidden = false;
  status.textContent = "正在加载分析模型…";
  const request = analysisRequest = new AbortController();
  const timeout = setTimeout(() => request.abort(), 5000);
  void (async () => {
    try {
      const response = await fetch("/api/match/analysis-plugin", {
        headers, signal: request.signal, cache: "no-store",
      });
      if (!response.ok) throw Error(response.status);
      const plugin = await response.json();
      if (analysisRequest !== request) return;
      if (plugin?.manifest?.id !== asset || !Array.isArray(plugin.manifest.layers) || typeof plugin.source !== "string")
        throw Error("分析模型与比赛不符");
      analysisPlugin = plugin;
      status.hidden = true;
      layerView.refresh();
    } catch {
      if (analysisRequest !== request) return;
      // Only an authenticated state poll can retry, and only for this match.
      analysisRetryAt = performance.now() + 3000;
      status.textContent = "分析模型暂时不可用，稍后自动重试";
    } finally {
      clearTimeout(timeout);
      if (analysisRequest === request) analysisRequest = undefined;
    }
  })();
}

function fieldMap(snapshot, isReplay = false) {
  const frame = snapshot.frame;
  return {
    ...state,
    robots: Object.fromEntries(Object.entries(frame.players).map(([id, { pose: [x, y, yaw] }]) => [
      id, { x, y, yaw },
    ])),
    sim_time_s: frame.t,
    generation: frame.generation,
    ball: frame.ball,
    replay: isReplay,
  };
}
function replayLayers(frame, { recording, paused, seek }) {
  const stamp = frame && `${frame.generation}:${frame.half}:${frame.blue_defends}`;
  if (recording !== replaySegment || stamp !== replayStamp || seek) {
    replaySegment = recording;
    replayStamp = stamp;
    replayScope = {};
  }
  const time = frame?.sim_time;
  const previous = frame && recording?.findLast(old => time - old.sim_time >= .04 - 1e-8);
  const snapshot = frame && poseReplaySnapshot(state, frame, previous);
  layerView?.updateReplay(snapshot ? {
    snapshot, context: replayScope, map: fieldMap(snapshot, true), paused,
    playback: {frame, recording, cursor: time},
  } : null, seek);
}
const cameraPreference = referee ? "refereeCamera" : "watchCamera";
const effects = watchEmbedded ? null : presentation(pitch);
const settings = watchEmbedded ? null : settingsCenter(() => {
  syncCamera();
  scene?.configure?.();
});
function sceneStatus(text, retry = false) {
  const loading = $("loading");
  loading.hidden = !text;
  if (loading.firstElementChild.textContent !== text) loading.firstElementChild.textContent = text;
  $("retry-render").hidden = !retry || watchEmbedded;
}

const studioReason = {
  "missing-time": "记录没有仿真时间，无法定位 3D 姿态",
  "outside-window": "超出此视图已接收的历史范围",
  "missing-frame": "此时刻缺少可用的姿态采样",
  "generation": "没有这一次比赛状态的姿态",
  "ambiguous-generation": "此时刻有多个比赛状态的姿态",
  "stream-reset": "姿态流已重置，请重新选择时间",
  "render-unavailable": "三维球场暂不可用",
};
function isStudioHistory() { return studioHistory && studioCursor.mode === "history"; }
function reportStudio(status, detail = {}) {
  const report = { ...studioCursor, status, ...detail };
  if (studioReport && Object.keys(report).length === Object.keys(studioReport).length &&
      Object.entries(report).every(([key, value]) => studioReport[key] === value)) return;
  studioReport = report;
  if (isStudioHistory()) {
    if (status !== "waiting") clearTimeout(studioWait);
    const label = studioCursor.simTime === null ? "Studio 轨迹" : `Studio 轨迹 · ${studioCursor.simTime.toFixed(3)} s`;
    $("field").dataset.studioCursor = status;
    $("field").setAttribute("aria-label", "Studio 轨迹球场");
    sceneStatus(status === "shown" ? "" : `${label} · ${studioReason[report.reason] ?? "等待姿态"}`,
      report.reason === "render-unavailable");
    if (status === "shown") displayFrame(studioPose, label);
    else {
      for (const id of ["blue-score", "red-score", "clock", "ball"]) $(id).textContent = "–";
      $("phase").textContent = "轨迹";
    }
  }
  updateSignal();
  playtest.timelineStatus(report);
}
function setStudioCursor(cursor) {
  if (cursor.mode === studioCursor.mode && cursor.simTime === studioCursor.simTime &&
      cursor.generation === studioCursor.generation && studioReport) {
    playtest.timelineStatus(studioReport);
    return;
  }
  studioCursor = cursor;
  studioPose = null;
  studioReport = null;
  studioWaitExpired = false;
  clearTimeout(studioWait);
  playtest.setHistorical(isStudioHistory());
  if (scene) {
    scene.replay = null;
    scene.snap = true;
  }
  if (isStudioHistory()) {
    studioWait = setTimeout(() => {
      studioWaitExpired = true;
      refreshStudioPose();
    }, 1200);
    refreshStudioPose();
  } else {
    delete $("field").dataset.studioCursor;
    $("field").setAttribute("aria-label", scene?.tactical2d ? "实时二维球场" : "实时三维球场");
    if (scene?.status === "ready") sceneStatus("");
    else if (scene?.tactical2d) sceneStatus(scene.detail, true);
    else sceneStatus("正在连接球场");
    if (state) displayFrame();
    reportStudio(scene?.tactical2d ? "live" : "waiting");
  }
}
function refreshStudioPose(checkBoundary = false) {
  if (!isStudioHistory()) return;
  if (studioCursor.simTime === null) {
    reportStudio("unavailable", { reason: "missing-time" });
    return;
  }
  if (studioReport?.reason === "stream-reset") return;
  if (scene?.tactical2d || scene?.status === "error") {
    studioPose = null;
    reportStudio("unavailable", { reason: "render-unavailable" });
    return;
  }
  if ((!studioPose || checkBoundary) && scene?.rig) {
    const { frame, status, reason } = studioHistory.at(studioCursor.simTime, studioCursor.generation, scene.models.poseQuaternions);
    if (frame && !studioPose) studioPose = frame;
    else if (reason === "ambiguous-generation" || (!studioPose && status === "unavailable")) {
      if (studioPose) {
        studioPose = scene.replay = null;
        playtest.setHistorical(true);
      }
      reportStudio(status, { reason });
      return;
    }
  }
  if (studioPose) {
    if (scene.replay !== studioPose) {
      scene.replay = studioPose;
      scene.snap = true;
      reportStudio("waiting");
    }
  } else if (studioWaitExpired) reportStudio("unavailable", { reason: "missing-frame" });
  else reportStudio("waiting");
}

if (playtest) {
  document.title = "EFC Arena · Playtest";
} else if (referee) {
  document.title = "EFC Arena · 裁判台";
  $("desk").hidden = false;
  document.querySelector(".shell").classList.add("referee");
}
$(referee ? "referee-link" : "watch-link").setAttribute("aria-current", "page");

function eventLabel(event) {
  if (event.kind === "goal") return `${team(event.team)}进球`;
  if (event.detail === "restart_second_touch" && event.kind === "foul") {
    return `发球者二次触球 · ${team(event.restart_team)}${names[event.restart]}`;
  }
  if (event.kind === "new_match") return event.previous_score
    ? `新一局 · 上局 ${event.previous_score.join(" : ")}` : "准备开球";
  if (event.restart) return [team(event.restart_team), names[event.restart]].filter(Boolean).join(" ");
  const name = event.kind === "automatic_penalty" && event.reason === "incapable_robot"
    ? "失能判罚" : names[event.kind] || "比赛事件";
  if (!event.robot_id) return name;
  const sides = [...new Set(Object.values(state.teams))].sort((a, b) => a - b);
  return `${team(sides.indexOf(state.teams[event.robot_id]))} ${state.player_numbers[event.robot_id]} 号 · ${name}`;
}

function controls() {
  const isSet = state?.phase === "set";
  const preKickoff = ["initial", "ready"].includes(state?.phase);
  const paused = state?.paused;
  const readOnly = !authorized || state?.referee_controls === false;
  const hardwareWarmup = state?.hardware_only && preKickoff;
  const waiting = state?.waiting_for_robots;
  const hardwareWaiting = state?.hardware_only && Object.values(state.inspection || {})
    .some(view => !["ready", "active"].includes(view.external_status));
  const disabled = readOnly || !online || pending || hardwareWarmup || waiting;
  $("actions").hidden = readOnly;
  $("penalty").hidden = readOnly;
  const button = $("toggle-play");
  button.dataset.action = preKickoff ? "start" : paused || isSet ? "resume" : "pause";
  const icon = `/icons/${paused || isSet || preKickoff ? "play" : "pause"}.svg`;
  if (button.querySelector("img").getAttribute("src") !== icon) button.querySelector("img").src = icon;
  button.querySelector("span").textContent = hardwareWarmup ? "等待硬件开球"
    : waiting ? "等待机器人就绪"
    : (isSet || paused) && hardwareWaiting ? "等待硬件就绪"
    : isSet || preKickoff ? "开球" : paused ? "继续比赛" : "暂停比赛";
  button.disabled = disabled || (!preKickoff && !isSet && state?.phase !== "play")
    || ((isSet || paused) && hardwareWaiting);
  const restart = $("restart");
  const fresh = ["initial", "finished"].includes(state?.phase);
  restart.dataset.action = fresh ? "new_match" : "restart";
  restart.querySelector("span").textContent = state?.phase === "initial" ? "准备开球" : names[restart.dataset.action];
  restart.disabled = disabled || (!fresh && !isSet && state?.phase !== "play");
  $("penalty").disabled = disabled || !state?.inspection || (!isSet && state.phase !== "play");
}

function displayFrame(frame, title) {
  const data = frame || state;
  $("blue-score").textContent = data.score[0];
  $("red-score").textContent = data.score[1];
  $("clock").textContent = clock(frame ? data.clock : data.clock_s);
  const period = data.halves === 2 ? (data.half === 2 ? "下半场" : "上半场") : "";
  $("phase").textContent = frame ? "回放" : data.waiting_for_robots ? "等待机器人就绪"
    : data.phase === "finished" ? (data.half < data.halves ? "中场休息" : "已结束")
    : data.paused && data.phase === "play" ? "已暂停" : (period && data.phase === "play" ? period : phases[data.phase]);
  $("ball").textContent = data.ball ? data.ball.slice(0, 2).map(v => v.toFixed(2)).join(" / ") : "–";
  const last = state.events.at(-1);
  const currentFoul = !frame && last?.kind === "foul" && last.restart === data.set_play &&
    last.restart_team === data.set_play_team;
  $("current-call").textContent = title || (data.set_play !== "none" && !currentFoul
    ? [team(data.set_play_team), names[data.set_play]].filter(Boolean).join(" ")
    : last ? eventLabel(last) : "–");
}

function display(data) {
  // GC also advances generation on a pause, kick-off and set play. The live
  // sources discard stale samples themselves. Keep the viewer's choices and
  // any independently playing clip until the match actually rewinds.
  const rewound = state && (data.sim_time_s < state.sim_time_s || data.generation < state.generation);
  state = data;
  if (rewound) {
    replay?.reset();
    layers?.reset();
    liveSource?.reset();
    layerView?.reset();
  }
  playtest?.update(data);
  updateAnalysisPlugin(data.analysis_asset);
  if (!watchEmbedded) {
    if (!scene?.tactical2d) replay?.update(data);
    if (scene?.replay || isStudioHistory()) effects.reset();
    else {
      effects.match(data);
      displayFrame();
    }
    const sides = Object.values(data.teams).sort((a, b) => a - b);
    const first = sides.filter(id => id === sides[0]).length;
    $("teams").textContent = `${first} VS ${sides.length - first}`;
    $("dimensions").textContent = `${data.field.length} × ${data.field.width}`;
  }
  if (referee && data.events.length) {
    const stamp = JSON.stringify(data.events);
    if (stamp !== eventStamp) {
      eventStamp = stamp;
      const items = [...data.events].reverse().map(event => {
        const li = document.createElement("li");
        const detail = document.createElement("div");
        const origin = document.createElement("span");
        origin.textContent = event.evidence?.trigger === "player_request" ? "球员申请"
          : ["auto", "auto_referee"].includes(event.source) ? "自动判罚" : "裁判台";
        detail.append(eventLabel(event), document.createElement("br"), origin);
        const time = document.createElement("time");
        time.textContent = clock(event.sim_time_s);
        time.title = "仿真时间";
        li.append(detail, time);
        return li;
      });
      $("event-list").replaceChildren(...items);
    }
  }
  if (referee) {
    setAccess(Boolean(data.inspection));
    $("analysis-link").hidden = !authorized || !data.analysis_available;
    const analysisLabel = $("analysis-link").querySelector("span");
    if (data.hardware_only && analysisLabel.textContent !== "比赛回放") {
      analysisLabel.textContent = "比赛回放";
    }
    inspector.update(data);
  }
  layers?.update(data, layersRobot());
  if (layerView) {
    const snapshot = liveSource.update(data);
    layerView.updateLive(snapshot ? {
      snapshot, context: `live:${snapshot.frame.generation}:${snapshot.half}:${snapshot.blue_defends}`,
      map: data, paused: snapshot.paused, label: playtest ? "Playtest" : "直播",
    } : null);
  }
  controls();
  if (scene) scene.spectatorPaused = data.playtest_clock?.paused === true;
  if (watchFollow) syncCamera();
  scene?.update?.(data);
  snapshotSink?.(data);
  if (!sceneRequested) {
    sceneRequested = true;
    void mountArena(Boolean(data.game));
  }
}

async function mountArena(hasPoses) {
  try {
    const [{ Arena }, replayModule] = await Promise.all([
      import("/arena.js"), hasPoses && !referee && !watchEmbedded && !studioHistory ? import("/match-replay.js") : null,
    ]);
    const overlay = $("numbers"), ctx = watchEmbedded ? null : overlay.getContext("2d");
    const arena = scene = new Arena($("field"), () => {
      if (arena !== scene) return;
      if (arena.status === "error") {
        replay?.reset();
        mountFlatScene(arena.detail, arena.retry);
        return;
      }
      const historyFrame = studioPose && arena.replay === studioPose;
      if (isStudioHistory()) {
        if (historyFrame) reportStudio("shown", { frameTime: studioPose.sim_time, frameGeneration: studioPose.generation });
        else refreshStudioPose();
      } else {
        sceneStatus("");
        if (studioHistory) reportStudio("live");
      }
      settings?.setRenderer(true, arena.hasAlternateFinish);
      if (watchEmbedded) return;
      const ratio = Math.min(devicePixelRatio, 2);
      const w = Math.round(arena.w * ratio), h = Math.round(arena.h * ratio);
      if (overlay.width !== w || overlay.height !== h) {
        overlay.width = w; overlay.height = h;
      }
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      ctx.clearRect(0, 0, arena.w, arena.h);
      const jerseys = arena.labels(ctx, Boolean(playtest));
      if (playtest && arena.frame && !layerView?.flat && (!isStudioHistory() || historyFrame)) {
        playtest.draw(ctx, {
          robots: arena.frame.robots, generation: arena.frame.generation, time: arena.frame.sim_time,
          project: point => arena.project(point), jerseys, replay: Boolean(arena.replay || arena.inspectionPose),
          head: id => {
            const unit = arena.units.get(id);
            return unit?.head.getWorldPosition(unit.root.position.clone());
          },
        });
      }
      if (replay && state.phase === "play" && (playtest ? arena.latest.recorded === true : !state.paused))
        replay.capture(arena.latest);
    }, preferences);
    if (replayModule) {
      replay = replayModule.replayDesk(arena, pitch, displayFrame, {
        onPlayback: replayLayers, onCapture: layers?.capture, getHeaders: () => headers,
        ...(playtest?.embedded ? {
          onRerun: simTime => playtest.rerunFromFrame(simTime),
          canRerun: () => playtest.readyToRerun,
        } : {}),
      });
      replay.update(state);
    }
    arena.retry = () => {
      if (scene !== arena) {
        scene?.detach?.();
        scene = arena;
      }
      $("field-canvas").hidden = true;
      $("field").classList.remove("renderer-fallback");
      if (!isStudioHistory()) {
        $("field").setAttribute("aria-label", "实时三维球场");
        sceneStatus("正在连接球场");
      }
      settings?.setRenderer(true);
      pitch.querySelector(".highlights").hidden = !replay;
      showCameras([...(hasPoses ? ["auto", "ball"] : []), "broadcast", "free", "top", "follow"],
        !hasPoses || playtest || referee || state.field.type === "fifa_11v11" ? "broadcast" : "auto");
      overlay.hidden = watchEmbedded;
      arena.spectatorPaused = state.playtest_clock?.paused === true;
      if (hasPoses) {
        const token = headers.Authorization?.slice("Bearer ".length);
        void arena.attach(token, state.game, null, studioHistory ? {
          onPose(frame) {
            const boundary = studioHistory.capture(frame);
            if (boundary === "reset" && isStudioHistory() && studioCursor.simTime !== null) {
              studioPose = arena.replay = null;
              playtest.setHistorical(true);
              reportStudio("unavailable", { reason: "stream-reset" });
            } else if (!studioPose || boundary === "generation" && studioCursor.generation === undefined) {
              refreshStudioPose(Boolean(boundary));
            }
          },
        } : undefined);
      } else {
        const { field, ball_radius, teams, player_numbers } = state;
        void arena.attach(null, { field, ball_radius, teams, player_numbers }, null, {
          snapshot: true,
          poseSource(signal, receive) {
            snapshotSink = match => receive({ generation: match.generation, sim_time: match.sim_time_s,
              robots: match.robots, ball: match.ball });
            signal.addEventListener("abort", () => { snapshotSink = null; }, { once: true });
            snapshotSink(state);
          },
        });
      }
      arena.setCamera(camera);
      layerView?.refresh();
      refreshStudioPose();
    };
    arena.retry();
  } catch (error) {
    console.warn("Arena", error);
    mountFlatScene("三维球场未加载", scene?.retry);
  }
}

function mountFlatScene(detail, retry) {
  scene?.detach?.();
  settings?.setRenderer(false);
  pitch.querySelector(".highlights").hidden = true;
  $("numbers").hidden = true;
  const canvas = $("field-canvas");
  canvas.hidden = false;
  $("field").classList.add("renderer-fallback");
  scene = makeFlatScene(canvas, playtest);
  scene.retry = retry;
  scene.detail = `${detail} · 当前为 2D`;
  scene.update(state);
  showCameras(["broadcast", "follow"], "broadcast");
  if (!isStudioHistory()) {
    $("field").setAttribute("aria-label", "实时二维球场");
    sceneStatus(scene.detail, true);
  }
  refreshStudioPose();
  layerView?.refresh();
}

function signal(live) {
  if (live !== online && watchEmbedded && window.parent !== window) {
    window.parent.postMessage({ source: "efc-arena", type: live ? "ready" : "disconnected" }, "*");
  }
  online = live;
  if (!live) {
    effects?.reset();
    liveSource?.reset();
    if (accessDenied) {
      setAccess(false);
      inspector?.update(null);
      layers?.reset();
      resetAnalysisPlugin();
      replay?.reset();
      layerView?.reset();
    } else {
      layers?.disconnected();
      layerView?.updateLive(null);
    }
  }
  playtest?.signal(live);
  if (scene && !live) scene.spectatorPaused = false;
  updateSignal();
  if (!live && !sceneRequested && !isStudioHistory()) sceneStatus("暂未连上球场");
  controls();
}

function updateSignal() {
  const history = isStudioHistory();
  $("signal").dataset.live = String(online && !history);
  const label = history ? studioCursor.simTime === null ? "无时间记录" : `轨迹 ${studioCursor.simTime.toFixed(3)} s`
    : online ? "实时信号" : "信号中断";
  const text = $("signal").querySelector("span");
  if (text.textContent !== label) text.textContent = label;
}

async function poll() {
  const startedAt = revision;
  try {
    const response = await fetch("/api/match/state", { headers, signal: AbortSignal.timeout(2000) });
    if (response.status === 403 && startedAt === revision) {
      accessDenied = true;
      signal(false);
      if (!sceneRequested) sceneStatus(playtest ? "请从 Studio 重新打开本地测试球场" :
        referee ? "请使用裁判授权链接" : "请使用观战授权链接");
      return;
    }
    if (!response.ok) throw Error(response.status);
    const payload = await response.json();
    if (!payload.teams || !payload.field) throw Error("match snapshot not ready");
    if (startedAt === revision) {
      display(payload);
      signal(true);
    }
  } catch {
    if (startedAt === revision) signal(false);
  } finally {
    if (!accessDenied) setTimeout(poll, document.hidden ? 800 : 85);
  }
}

function setAccess(result) {
  const changed = authorized !== result;
  authorized = result;
  if (!authorized) $("analysis-link").hidden = true;
  $("access").dataset.authorized = String(authorized);
  $("access").textContent = authorized ? state?.referee_controls === false ? "只读检查" : "裁判权限" : "只读";
  if (!authorized) $("feedback").textContent = "请用启动终端提供的裁判链接进入";
  else if (changed) $("feedback").textContent = "";
}

async function command(action, robotId, generation = state?.generation) {
  if (!authorized || !online || pending) return;
  pending = true;
  const requestHeaders = headers;
  const label = robotId ? `${inspector.label} · ${names[action]}` : names[action];
  $("feedback").textContent = `${label} · 等待比赛确认…`;
  controls();
  try {
    const response = await fetch("/api/referee/action", {
      method: "POST", headers: { ...requestHeaders, "Content-Type": "application/json" },
      body: JSON.stringify({ action, robot_id: robotId, generation }),
      signal: AbortSignal.timeout(5000),
    });
    const applied = await response.json();
    if (requestHeaders !== headers) return;
    revision++;
    if (applied.state) display(applied.state);
    if (response.status === 403) {
      setAccess(false);
      inspector.update(null);
      layers?.reset();
      layerView?.refresh();
    } else {
      $("feedback").textContent = response.ok ? `${label} · 已生效`
        : applied.reason === "stale_generation" ? "比赛已切换，请核对状态后重试"
        : applied.reason === "hardware_start_pending" ? "正在等待首轮硬件开球"
        : applied.reason === "hardware_not_ready" ? "硬件尚未就绪"
        : applied.reason === "robots_not_ready" ? "机器人尚未就绪"
        : response.status === 409 ? "当前比赛状态不允许此操作" : "未收到比赛确认，请核对场上状态";
    }
  } catch {
    $("feedback").textContent = "未收到比赛确认，请核对场上状态";
  } finally {
    pending = false;
    controls();
  }
}

function syncCamera() {
  if (!cameraModes) return;
  const watchTarget = watchFollow && Object.hasOwn(state.teams, watchFollow) ? watchFollow : null;
  const focus = playtest?.focus ?? (watchFollowing ? watchTarget : null);
  scene.setSpectatorFocus(focus);
  $("watch-follow").hidden = !watchTarget;
  const preferred = focus ? "follow" : playtest ? playtestCamera : preferences[cameraPreference];
  const mode = cameraModes.includes(preferred) ? preferred : cameraDefault;
  if (camera === mode) return;
  camera = mode;
  scene.setCamera(mode);
  for (const button of document.querySelectorAll("[data-camera]")) {
    button.setAttribute("aria-pressed", String(button.dataset.camera === mode));
  }
}
function showCameras(modes, fallback) {
  cameraModes = modes;
  cameraDefault = fallback;
  camera = null;
  for (const button of document.querySelectorAll("[data-camera]")) {
    if (button.dataset.camera !== "follow") button.hidden = !modes.includes(button.dataset.camera);
  }
  document.querySelector(".segments").hidden = false;
  syncCamera();
}
for (const button of document.querySelectorAll("[data-camera]")) {
  button.addEventListener("click", () => {
    if (playtest) {
      playtestCamera = button.dataset.camera;
      playtest.setFollowing(false);
      return;
    }
    watchFollowing = button.dataset.camera === "follow";
    if (watchFollowing) {
      syncCamera();
      return;
    }
    preferences[cameraPreference] = button.dataset.camera;
    settings.save();
  });
}
$("retry-render").onclick = () => scene?.retry ? scene.retry() : location.reload();
$("full").hidden = !document.fullscreenEnabled;
$("full").addEventListener("click", async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.querySelector(".pitch").requestFullscreen();
  } catch {
    $("full").title = "当前无法进入全屏";
  }
});
document.addEventListener("fullscreenchange", () => {
  const full = Boolean(document.fullscreenElement);
  $("full").title = full ? "退出全屏" : "全屏";
  $("full").setAttribute("aria-label", $("full").title);
  $("full").querySelector("img").src = `/icons/${full ? "minimize" : "maximize"}.svg`;
});
if (referee) {
  let penaltyRobotId, penaltyGeneration, restartGeneration;
  $("toggle-play").addEventListener("click", () => command($("toggle-play").dataset.action));
  $("restart").addEventListener("click", () => {
    const { action } = $("restart").dataset;
    restartGeneration = state.generation;
    const title = $("restart").querySelector("span").textContent;
    $("restart-title").textContent = `${title}？`;
    $("restart-detail").textContent = action === "new_match"
      ? "比分和计时归零，球和球员归位，等待裁判开球。"
      : "球和球员将回到开球位置，比分和比赛时间保留。";
    $("restart-confirm").value = action;
    $("restart-confirm").textContent = action === "new_match" ? `确认${title}` : "确认重开";
    $("confirm").returnValue = "cancel";
    $("confirm").showModal();
  });
  $("confirm").addEventListener("close", () => {
    const action = $("confirm").returnValue;
    if (action === "restart" || action === "new_match") void command(action, undefined, restartGeneration);
  });
  $("penalty").addEventListener("click", () => {
    if ($("penalty").dataset.action === "unpenalize") {
      void command("unpenalize", inspector.robotId);
      return;
    }
    penaltyRobotId = inspector.robotId;
    penaltyGeneration = state.generation;
    $("penalty-title").textContent = `判罚 ${inspector.label}？`;
    $("confirm-penalty").returnValue = "cancel";
    $("confirm-penalty").showModal();
  });
  $("confirm-penalty").addEventListener("close", () => {
    if ($("confirm-penalty").returnValue === "penalize") void command("penalize", penaltyRobotId, penaltyGeneration);
  });
}
window.addEventListener("hashchange", readAccessLink);
readAccessLink();
void poll();
