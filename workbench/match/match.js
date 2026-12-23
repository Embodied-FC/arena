import { makeInspector } from "/match-inspector.js";
import { preferences, settingsCenter } from "/settings.js";
import { presentation } from "/presentation.js";
import { makeTacticsScene, mountPlaytest, playtestMode } from "/match-playtest.js";
import { mountTacticalView } from "/tactics/view.js";
import { makeLiveSource } from "/tactics/sources/live.js";
import { poseReplaySnapshot } from "/tactics/sources/replay.js";
import { debugSnapshot } from "/tactics/sources/debug.js";

const $ = id => document.getElementById(id);
const referee = location.pathname.replace(/\/$/, "") === "/referee";
const studioMode = playtestMode(new URL(location.href));
const inspector = referee ? makeInspector() : null;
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
  effects.reset();
  liveTactics.reset();
  tactical.reset();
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
  restart: "重新开球", throw_in: "界外球", corner: "角球", goal_kick: "球门球", kickoff: "中圈开球",
  start: "开球", new_match: "开新一局", penalize: "判罚", unpenalize: "解除判罚",
};
const team = index => ["蓝方", "红方"][index] || "";
const clock = seconds => {
  const t = Math.max(0, Math.floor(seconds));
  return `${String(Math.floor(t / 60)).padStart(2, "0")}:${String(t % 60).padStart(2, "0")}`;
};

let state, scene, online = false, authorized = false, pending = false, revision = 0;
let camera, cameraModes, cameraDefault, sceneRequested = false, eventStamp = "";
let replay, playtestCamera = "broadcast";
const pitch = document.querySelector(".pitch");
const playtest = studioMode ? mountPlaytest({
  getHeaders: () => headers,
  onFocus: () => {
    scene?.setSpectatorFocus?.(playtest.focus);
    syncCamera();
  },
}) : null;
const liveTactics = makeLiveSource();
const tactical = mountTacticalView({
  field: $("field"),
  getScene: () => scene?.status === "error" ? null : scene,
  makeFlat: canvas => makeTacticsScene(canvas, playtest),
  pauseReplay: () => replay?.pause(),
});
let replaySegment, replayStamp, replayScope;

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
function replayTactics(frame, { recording, paused, seek }) {
  const stamp = frame && `${frame.generation}:${frame.half}:${frame.blue_defends}`;
  if (recording !== replaySegment || stamp !== replayStamp || seek) {
    replaySegment = recording;
    replayStamp = stamp;
    replayScope = {};
  }
  const previous = frame && recording?.findLast(old => frame.sim_time - old.sim_time >= .04 - 1e-8);
  const snapshot = frame && poseReplaySnapshot(state, frame, previous);
  tactical.updateReplay(snapshot ? { snapshot, context: replayScope, map: fieldMap(snapshot, true), paused } : null, seek);
}
const cameraPreference = referee ? "refereeCamera" : "watchCamera";
const effects = presentation(pitch);
const settings = settingsCenter(() => {
  syncCamera();
  scene?.configure?.();
});
function sceneStatus(text, retry = false) {
  const loading = $("loading");
  loading.hidden = !text;
  if (loading.firstElementChild.textContent !== text) loading.firstElementChild.textContent = text;
  $("retry-render").hidden = !retry;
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
  if (event.kind === "new_match") return event.previous_score
    ? `新一局 · 上局 ${event.previous_score.join(" : ")}` : "准备开球";
  if (event.restart) return [team(event.restart_team), names[event.restart]].filter(Boolean).join(" ");
  const name = names[event.kind] || "比赛事件";
  if (!event.seat) return name;
  const sides = [...new Set(Object.values(state.teams))].sort((a, b) => a - b);
  return `${team(sides.indexOf(state.teams[event.seat]))} ${state.player_numbers[event.seat]} 号 · ${name}`;
}

function controls() {
  const isSet = state?.phase === "set";
  const preKickoff = ["initial", "ready"].includes(state?.phase);
  const paused = state?.paused;
  const readOnly = !authorized || state?.referee_controls === false;
  const hardwareWarmup = state?.match_only && preKickoff;
  const hardwareWaiting = state?.match_only && Object.values(state.inspection || {})
    .some(view => !["ready", "active"].includes(view.external_status));
  const disabled = readOnly || !online || pending || hardwareWarmup;
  $("actions").hidden = readOnly;
  $("penalty").hidden = readOnly;
  const button = $("toggle-play");
  button.dataset.action = preKickoff ? "start" : paused || isSet ? "resume" : "pause";
  const icon = `/icons/${paused || isSet || preKickoff ? "play" : "pause"}.svg`;
  if (button.querySelector("img").getAttribute("src") !== icon) button.querySelector("img").src = icon;
  button.querySelector("span").textContent = hardwareWarmup ? "等待硬件开球"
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
  $("phase").textContent = frame ? "回放" : data.paused && data.phase === "play" ? "已暂停" : phases[data.phase];
  $("ball").textContent = data.ball ? data.ball.slice(0, 2).map(v => v.toFixed(2)).join(" / ") : "–";
  const last = state.events.at(-1);
  $("current-call").textContent = title || (data.set_play !== "none"
    ? [team(data.set_play_team), names[data.set_play]].filter(Boolean).join(" ")
    : last ? eventLabel(last) : "–");
}

function display(data) {
  state = data;
  playtest?.update(data);
  const live = liveTactics.update(data);
  const snapshot = playtest && live ? debugSnapshot(live, data, $("playtest-player").value) : live;
  tactical.updateLive(snapshot ? {
    snapshot, context: `live:${snapshot.frame.generation}:${snapshot.half}:${snapshot.blue_defends}`,
    map: data, paused: snapshot.paused, label: playtest ? "Playtest" : "直播",
  } : null);
  $("player-link").hidden = data.match_only === true;
  replay?.update(data);
  if (scene?.replay) effects.reset();
  else {
    effects.match(data);
    displayFrame();
  }
  const sides = Object.values(data.teams).sort((a, b) => a - b);
  const first = sides.filter(id => id === sides[0]).length;
  $("teams").textContent = `${first} VS ${sides.length - first}`;
  $("dimensions").textContent = `${data.field.length} × ${data.field.width}`;
  if (referee && data.events.length) {
    const stamp = JSON.stringify(data.events);
    if (stamp !== eventStamp) {
      eventStamp = stamp;
      const items = [...data.events].reverse().map(event => {
        const li = document.createElement("li");
        const detail = document.createElement("div");
        const origin = document.createElement("span");
        origin.textContent = event.source === "auto" ? "自动判罚" : "裁判台";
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
    if (data.match_only && analysisLabel.textContent !== "比赛回放") {
      analysisLabel.textContent = "比赛回放";
    }
    inspector.update(data);
  }
  controls();
  if (scene) scene.spectatorPaused = data.playtest_clock?.paused === true;
  scene?.update?.(data);
  if (!sceneRequested) {
    settings.setRenderer(Boolean(data.game), Boolean(data.game || data.filament_url));
    sceneRequested = true;
    if (data.game) {
      Promise.all([import("/arena.js"), import("/match-replay.js")]).then(([{ Arena }, { replayDesk }]) => {
        const overlay = $("numbers"), ctx = overlay.getContext("2d");
        overlay.hidden = false;
        const arena = scene = new Arena($("field"), overlay, () => {
          if (arena !== scene) return;
          if (arena.status === "error") {
            replay?.reset();
            if (playtest) mountTactics();
            else {
              sceneStatus(arena.detail, true);
              tactical.refresh();
            }
            return;
          }
          sceneStatus("");
          const ratio = Math.min(devicePixelRatio, 2);
          const w = Math.round(scene.w * ratio), h = Math.round(scene.h * ratio);
          if (overlay.width !== w || overlay.height !== h) {
            overlay.width = w; overlay.height = h;
          }
          ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
          ctx.clearRect(0, 0, scene.w, scene.h);
          const jerseys = scene.labels(ctx, Boolean(playtest));
          if (playtest && scene.frame && !tactical.flat) {
            playtest.draw(ctx, {
              robots: scene.frame.robots, generation: scene.frame.generation, time: scene.frame.sim_time,
              project: point => scene.project(point), jerseys, replay: Boolean(scene.replay),
              head: id => {
                const unit = scene.units.get(id);
                return unit?.head.getWorldPosition(unit.root.position.clone());
              },
            });
          }
          const recordable = playtest ? scene.latest.recorded === true : !state.paused;
          if (recordable && state.phase === "play") replay?.capture(scene.latest);
        }, preferences);
        if (!referee) {
          replay = replayDesk(scene, pitch, displayFrame, {
            onPlayback: replayTactics,
            ...(playtest?.embedded ? {
              onRerun: simTime => playtest.rerunFromFrame(simTime),
              canRerun: () => playtest.readyToRerun,
            } : {}),
          });
          replay.update(state);
        }
        scene.retry = () => {
          sceneStatus("正在连接球场");
          scene.spectatorPaused = state.playtest_clock?.paused === true;
          scene.attach(null, null, data.game);
          scene.setCamera(camera);
        };
        scene.setSpectatorFocus(playtest?.focus);
        showCameras(["auto", "broadcast", "ball", "free", "top", ...(playtest ? ["follow"] : [])],
          playtest || referee || data.field.type === "fifa_11v11" ? "broadcast" : "auto");
        scene.retry();
        tactical.refresh();
      }).catch(() => playtest ? mountTactics() : sceneStatus("三维球场未加载", true));
    } else if (playtest) {
      mountTactics();
    } else if (data.filament_url) {
      import("/match-filament.js").then(({ mountFilament }) => {
        scene = mountFilament($("match-render"), $("numbers"), data, sceneStatus, preferences);
        if (!scene) return;
        showCameras(["broadcast", "ball", "free"],
          matchMedia("(orientation: portrait) and (max-width: 590px)").matches ? "ball" : "broadcast");
        tactical.refresh();
      }).catch(() => sceneStatus("Filament 画面不可用"));
    } else {
      import("/match-scene.js").then(({ makeScene }) => {
        $("field-canvas").hidden = false;
        scene = makeScene($("field-canvas"), state);
        showCameras(["broadcast", "top"], "broadcast");
        sceneStatus("");
        tactical.refresh();
      }).catch(() => sceneStatus("战术图不可用"));
    }
  }
}

function mountTactics() {
  scene?.detach?.();
  replay = null;
  pitch.querySelector(".highlights").hidden = true;
  $("numbers").hidden = true;
  const canvas = $("field-canvas");
  canvas.hidden = false;
  $("field").setAttribute("aria-label", "实时战术球场");
  scene = makeTacticsScene(canvas, playtest);
  scene.update(state);
  scene.setSpectatorFocus(playtest?.focus);
  showCameras(["broadcast", "follow"], "broadcast");
  sceneStatus("");
  tactical.refresh();
}

function signal(live) {
  online = live;
  if (!live) {
    effects.reset();
    liveTactics.reset();
    tactical.updateLive(null);
  }
  playtest?.signal(live);
  if (scene && !live) scene.spectatorPaused = false;
  $("signal").dataset.live = String(live);
  $("signal").querySelector("span").textContent = live ? "实时信号" : "信号中断";
  if (!live && !sceneRequested) sceneStatus("暂未连上球场");
  controls();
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
  $("access").textContent = authorized ? state?.referee_controls === false ? "只读检查" : "房主权限" : "只读";
  if (!authorized) $("feedback").textContent = "请用启动终端提供的裁判链接进入";
  else if (changed) $("feedback").textContent = "";
}

async function command(action, seat, generation = state?.generation) {
  if (!authorized || !online || pending) return;
  pending = true;
  const requestHeaders = headers;
  const label = seat ? `${inspector.label} · ${names[action]}` : names[action];
  $("feedback").textContent = `${label} · 等待比赛确认…`;
  controls();
  try {
    const response = await fetch("/api/referee/action", {
      method: "POST", headers: { ...requestHeaders, "Content-Type": "application/json" },
      body: JSON.stringify({ action, seat, generation }),
      signal: AbortSignal.timeout(5000),
    });
    const applied = await response.json();
    if (requestHeaders !== headers) return;
    revision++;
    if (applied.state) display(applied.state);
    if (response.status === 403) {
      setAccess(false);
      inspector.update(null);
    } else {
      $("feedback").textContent = response.ok ? `${label} · 已生效`
        : applied.reason === "stale_generation" ? "比赛已切换，请核对状态后重试"
        : applied.reason === "hardware_start_pending" ? "正在等待首轮硬件开球"
        : applied.reason === "hardware_not_ready" ? "硬件尚未就绪"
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
  const preferred = playtest ? playtest.focus ? "follow" : playtestCamera : preferences[cameraPreference];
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
    button.hidden = !modes.includes(button.dataset.camera);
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
  let penaltySeat, penaltyGeneration, restartGeneration;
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
      void command("unpenalize", inspector.seat);
      return;
    }
    penaltySeat = inspector.seat;
    penaltyGeneration = state.generation;
    $("penalty-title").textContent = `判罚 ${inspector.label}？`;
    $("confirm-penalty").returnValue = "cancel";
    $("confirm-penalty").showModal();
  });
  $("confirm-penalty").addEventListener("close", () => {
    if ($("confirm-penalty").returnValue === "penalize") void command("penalize", penaltySeat, penaltyGeneration);
  });
}
window.addEventListener("hashchange", readAccessLink);
readAccessLink();
void poll();
