import { atTime } from "/timeline.js";

export function replayDesk(scene, host, displayFrame, {
  onRerun, canRerun = () => true, onPlayback, onCapture, getHeaders = () => ({}),
} = {}) {
  const $ = id => document.getElementById(id);
  const dialog = document.createElement("dialog");
  dialog.id = "game-stats";
  dialog.innerHTML = `<form method="dialog"><h2>比赛统计</h2>
    <button class="icon-button" title="关闭" aria-label="关闭"><img src="/icons/x.svg" alt=""></button></form>
    <div class="results"></div><h3>精彩时刻</h3><div class="clips"></div><p role="status"></p>`;
  const bar = document.createElement("div");
  bar.className = "playback";
  bar.hidden = true;
  bar.innerHTML = `<button class="icon-button" title="播放 / 暂停" aria-label="播放或暂停"><img src="/icons/pause.svg" alt=""></button>
    <span>回放</span><input type="range" min="0" step="any" aria-label="回放进度">
    <output></output><select aria-label="回放速度"><option value=".25">0.25×</option><option value=".5">0.5×</option>
    <option value="1" selected>1×</option><option value="2">2×</option></select><button>回直播</button>`;
  host.append(bar, dialog);
  const tools = host.querySelector(".highlights");
  tools.hidden = false;
  $("replay").disabled = true;
  const play = bar.firstElementChild, seek = bar.querySelector("input");
  const label = bar.querySelector("span");
  const rerun = onRerun && document.createElement("button");
  const history = [];
  let current, recording, origin, last, running, request, isClip, clipRequest = 0;
  if (rerun) {
    rerun.type = "button";
    rerun.textContent = "从此帧重跑";
    rerun.title = "结束本场测试并用当前代码重跑选中的场景";
    bar.insertBefore(rerun, bar.lastElementChild);
    rerun.onclick = () => {
      if (rerun.disabled || !scene.replay || !canRerun()) return;
      pause();
      onRerun(scene.replay.sim_time);
    };
  }
  const time = s => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
  const publish = (sought = false) => onPlayback?.(scene.replay || null, {
    recording, paused: !running, seek: sought,
  });
  function pause() {
    running = false;
    cancelAnimationFrame(request);
    play.firstChild.src = "/icons/play.svg";
    updateRerun();
    publish();
  }
  function updateRerun() {
    if (!rerun) return;
    // A highlight's final frame shows the ball before the referee places it.
    // The physics recording at that timestamp shows the subsequent placement.
    const beforePlacement = isClip && scene.replay === recording?.at(-1);
    rerun.disabled = running || scene.replay?.recorded !== true || beforePlacement || !canRerun();
    rerun.title = beforePlacement ? "判罚前的结尾画面没有可重跑的物理帧"
      : running ? "暂停回放或拖动进度选择一帧" : "结束本场测试并用当前代码重跑选中的场景";
  }
  const atEnd = () => seek.valueAsNumber >= Number(seek.max);
  function sample(sought = false) {
    const time = origin + seek.valueAsNumber;
    const exact = () => recording.findLast(frame => frame.sim_time <= time + 1e-8) || recording[0];
    scene.replay = atEnd() ? recording.at(-1) : rerun ? exact() : atTime(recording, time, scene.poseQuaternions);
    displayFrame(scene.replay, label.textContent);
    const output = bar.querySelector("output");
    output.textContent = rerun ? `${scene.replay.sim_time.toFixed(3)}s` : `${seek.valueAsNumber.toFixed(1)}s`;
    if (rerun) output.title = "录像仿真时间";
    updateRerun();
    publish(sought);
  }
  function tick(now) {
    seek.value = seek.valueAsNumber + Math.max(0, now - last) / 1000 * Number(bar.querySelector("select").value);
    last = now;
    sample();
    if (atEnd()) pause();
    else request = requestAnimationFrame(tick);
  }
  function toggle() {
    if (running) return pause();
    if (atEnd()) {
      seek.value = 0;
      sample(true);
    }
    last = performance.now();
    running = true;
    play.firstChild.src = "/icons/pause.svg";
    updateRerun();
    publish();
    request = requestAnimationFrame(tick);
  }
  function live() {
    pause();
    scene.replay = recording = null;
    scene.snap = true;
    bar.hidden = true;
    tools.hidden = false;
    host.classList.remove("replaying");
    displayFrame();
    publish();
  }
  function start(frames, title, highlight = false) {
    if (!frames.length) return;
    pause();
    recording = frames;
    isClip = highlight;
    origin = frames[0].sim_time;
    // Match the stream precision: range inputs can round 5.960000000000001 down to 5.96.
    seek.max = (frames.at(-1).sim_time - origin).toFixed(5);
    seek.value = 0;
    label.textContent = title;
    scene.snap = true;
    tools.hidden = true;
    bar.hidden = false;
    host.classList.add("replaying");
    host.querySelector(".match-banner").hidden = true;
    sample(); toggle();
  }
  seek.oninput = () => { pause(); sample(true); };
  play.onclick = toggle;
  bar.lastElementChild.onclick = live;
  $("replay").onclick = () => start(history.slice(), "即时回放");
  $("statistics").onclick = () => { drawStats(); dialog.showModal(); };
  dialog.onclose = () => { clipRequest++; dialog.querySelector("p").textContent = ""; };
  function drawStats() {
    const { stats, teams, score, phase } = current;
    const total = team => Object.entries(stats.touches).reduce((n, [key, value]) => n + (teams[key] === team ? value : 0), 0);
    dialog.querySelector("h2").textContent = phase === "finished" ? "赛后统计" : "比赛统计";
    dialog.querySelector(".results").innerHTML = `
      <b>蓝方</b><span>比分</span><b>红方</b>
      <strong>${score[0]}</strong><span>${time(current.clock_s)}</span><strong>${score[1]}</strong>
      <b>${total(1)}</b><span>触球次数</span><b>${total(2)}</b>
      <span class="summary">全场出界 ${stats.outs} 次</span>`;
    const clips = dialog.querySelector(".clips");
    if (clips.dataset.ids === stats.highlights.map(c => c.id).join(",")) return;
    clips.dataset.ids = stats.highlights.map(c => c.id).join(",");
    clips.textContent = stats.highlights.length ? "" : "暂无进球或角球";
    for (const clip of stats.highlights.slice().reverse()) {
      const button = document.createElement("button");
      const title = `${["蓝方", "红方"][clip.team] || ""}${clip.kind === "goal" ? "进球" : "角球"}`;
      button.textContent = `${time(clip.clock)}　${title}　${clip.score.join(" : ")}`;
      button.onclick = async () => {
        const id = ++clipRequest;
        try {
          const response = await fetch(`/api/game/clip/${clip.id}`, { headers: getHeaders() });
          if (!response.ok) throw Error();
          const data = await response.json();
          if (id !== clipRequest || !dialog.open) return;
          dialog.close();
          start(data.frames, title, true);
        } catch { dialog.querySelector("p").textContent = "该片段已不可用"; }
      };
      clips.append(button);
    }
  }
  return {
    pause,
    reset() {
      history.length = 0;
      onCapture?.(null);
      $("replay").disabled = true;
      clipRequest++;
      live();
    },
    capture(frame) {
      if (!frame || (rerun && frame.recorded !== true)) return;
      const previous = history.at(-1);
      if (frame === previous) return;
      if (frame.generation !== previous?.generation || frame.half !== previous?.half) history.length = 0;
      if (frame.sim_time !== history.at(-1)?.sim_time) {
        history.push(frame);
        onCapture?.(frame);
      }
      while (history.length && frame.sim_time - history[0].sim_time > 10) history.shift();
      $("replay").disabled = history.length < 2;
    },
    update(state) {
      const finished = state.phase === "finished" && current?.phase !== "finished";
      if (current && state.clock_s < current.clock_s) {
        this.reset();
        dialog.close();
      }
      current = state;
      updateRerun();
      if (dialog.open || finished) drawStats();
      if (finished && !recording && !dialog.open) dialog.showModal();
    },
  };
}
