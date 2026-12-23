import { atTime } from "./timeline.js";
import { clubCrest } from "./club.js";

const teamNames = ["蓝方", "红方"];
const scoreText = score => score.join(" : ");
const clockText = seconds => {
  const s = Math.max(0, Math.floor(seconds));
  return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
};

export function liveMoment(previous, current) {
  if (!previous) return null;
  if (current.match.phase === "finished" && previous.match.phase !== "finished")
    return { kind: "finish" };
  if (current.match.phase === "play" && !current.match.paused &&
      (previous.match.phase !== "play" || newRound(previous, current)))
    return { kind: "kickoff" };
  if (current.match.phase !== "play") return null;
  const team = current.match.score.findIndex((n, i) => n > previous.match.score[i]);
  return team < 0 ? null : { kind: "goal", team, score: current.match.score, clock: current.match.clock_s };
}

function newRound(previous, current) {
  return previous && previous.generation !== current.generation &&
    (current.match.clock_s + 0.25 < previous.match.clock_s ||
      current.match.score.some((n, i) => n < previous.match.score[i]));
}

export function matchingGoal(highlights, goal) {
  return (highlights || []).reduce((best, clip) => {
    if (clip.kind !== "goal" || clip.team !== goal.team ||
        !Array.isArray(clip.score) || clip.score.length !== goal.score.length ||
        clip.score.some((n, i) => n !== goal.score[i]) || !Number.isFinite(clip.clock) ||
        Math.abs(clip.clock - goal.clock) > 1.25) return best;
    return !best || Math.abs(clip.clock - goal.clock) < Math.abs(best.clock - goal.clock) ? clip : best;
  }, null);
}

export function recordedFrames(frames, generation) {
  if (!Array.isArray(frames) || frames.length < 2) return [];
  const first = frames[0]?.generation, last = frames.at(-1)?.generation;
  if (!Number.isInteger(first) || (last !== first && last !== first + 1) ||
      (generation != null && last !== generation)) return [];
  const usable = [];
  for (const [i, frame] of frames.entries()) {
    // The referee changes generation just before capturing the final shot
    // pose. Placement happens afterwards; the clip contains no kickoff pose.
    const expected = i === frames.length - 1 ? last : first;
    if (frame?.generation !== expected || !Number.isFinite(frame.sim_time) ||
        !frame.poses || !Array.isArray(frame.ball) || frame.ball.length < 7 ||
        !frame.ball.slice(0, 7).every(Number.isFinite)) return [];
    const previous = usable.at(-1);
    if (previous && frame.sim_time < previous.sim_time) return [];
    const pose = frame.generation === first ? frame : { ...frame, generation: first };
    if (previous?.sim_time === frame.sim_time) usable[usable.length - 1] = pose;
    else usable.push(pose);
  }
  return usable.length >= 2 ? usable : [];
}

export function touchSummary(touches, teams, seat) {
  if (!touches || !teams) return null;
  const sides = [null, null];
  for (let i = 0; i < sides.length; i++) {
    const seats = Object.keys(teams).filter(key => teams[key] === i + 1);
    if (seats.length && seats.every(key => Number.isInteger(touches[key]) && touches[key] >= 0))
      sides[i] = seats.reduce((sum, key) => sum + touches[key], 0);
  }
  return { personal: Number.isInteger(touches[seat]) && touches[seat] >= 0 ? touches[seat] : null, sides };
}

export function clubMatchSummary(observation, state, teams, seat, sessionId) {
  const match = observation?.match;
  const side = teams?.[seat] - 1;
  if (match?.phase !== "finished" || !Number.isInteger(observation.generation) ||
      !sessionId || (side !== 0 && side !== 1)) return null;
  const sameFinish = state?.phase === "finished" && state.generation === observation.generation;
  const stats = sameFinish ? touchSummary(state.stats?.touches, teams, seat) : null;
  return {
    id: `${sessionId}:${observation.generation}`,
    score: match.score, side, duration: match.clock_s,
    touches: stats?.personal ?? null, teamTouches: stats?.sides ?? [null, null],
    opponentName: teamNames[1 - side],
  };
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

export function matchday(host, { play, exit, fieldFocus, settings = {}, club }) {
  const root = element("div", "matchday");
  root.hidden = true;
  root.innerHTML = `
    <div class="md-screen" hidden>
      <section class="md-card md-intro" aria-labelledby="md-intro-title" hidden>
        <div class="md-tag"><span>EFC ARENA</span><span data-format></span></div>
        <h2 id="md-intro-title">首发阵容</h2>
        <div class="md-lineup"></div>
        <div class="md-actions"><button type="button" class="md-primary" data-play>开球</button>
          <button type="button" data-exit>返回主菜单</button></div>
        <p class="md-message" role="status"></p>
      </section>
      <section class="md-card md-final" aria-labelledby="md-final-title" hidden>
        <div class="md-tag"><span>EFC ARENA</span><span>全场结束</span></div>
        <h2 id="md-final-title"></h2>
        <div class="md-scoreline"></div>
        <div class="md-stats"></div>
        <div class="md-highlights"><h3>精彩时刻</h3><div class="md-clips"></div></div>
        <div class="md-actions"><button type="button" class="md-primary" data-play>再来一局</button>
          <button type="button" data-exit>返回主菜单</button></div>
        <p class="md-message" role="status"></p>
      </section>
    </div>
    <div class="md-call" role="status" hidden></div>
    <section class="md-replay" aria-label="比赛回放" hidden>
      <div class="md-picture" aria-hidden="true"></div>
      <header><span class="md-replay-tag"></span><strong></strong></header>
      <div class="md-replay-controls"><progress max="1" value="0" aria-label="回放进度"></progress>
        <button type="button" title="Esc / R3" aria-keyshortcuts="Escape">跳过</button></div>
    </section>`;
  host.append(root);
  const $ = selector => root.querySelector(selector);
  const screen = $(".md-screen"), intro = $(".md-intro"), final = $(".md-final");
  const callout = $(".md-call"), replay = $(".md-replay"), picture = $(".md-picture");
  let config, seat, observation, sessionPlayed, screenName, pending, padIndex, padDown = [];
  let lineupKey = "", callTimer, stateSource, clipSource, replayScene, replayFrame;
  const localSessionId = crypto.getRandomValues(new Uint32Array(4)).join("-");
  const ownSide = () => config.teams[seat] - 1;
  const teamName = index => (index === ownSide() ? club?.profile().teamName : null) || teamNames[index];
  const clipTitle = clip => `${teamName(clip.team) || ""}${clip.kind === "goal" ? "进球" : "角球"}`;

  function teamBrand(tag, index, className = "") {
    const label = element(tag, `md-team-brand ${className}`);
    const profile = index === ownSide() && club?.profile();
    if (profile) {
      const mark = element("span", "md-team-crest");
      mark.style.setProperty("--kit-primary", profile.primaryColor);
      mark.style.setProperty("--kit-secondary", profile.secondaryColor);
      mark.innerHTML = clubCrest(profile.badge);
      label.append(mark);
    }
    label.append(element("span", "", teamName(index)));
    return label;
  }

  function recordResult(state) {
    if (!club) return;
    const summary = clubMatchSummary(observation, state, config.teams, seat,
      config.quick_game.session_id || localSessionId);
    if (summary) club.record(summary);
  }

  function focusDefault() {
    const panel = screenName === "lineup" ? intro : screenName === "result" ? final : null;
    if (!panel || document.querySelector("dialog[open]")) return;
    const button = panel.querySelector("[data-play]:not(:disabled), [data-exit]:not(:disabled)");
    button?.focus({ preventScroll: true });
  }

  function setScreen(name) {
    if (screenName === name) return;
    screenName = name;
    screen.hidden = name !== "lineup" && name !== "result";
    intro.hidden = name !== "lineup";
    final.hidden = name !== "result";
    if (!screen.hidden) {
      focusDefault();
      // The app reveals the field after the first observation.
      requestAnimationFrame(() => {
        if (screenName === name && !root.contains(document.activeElement)) focusDefault();
      });
    }
  }

  function liveCall(label, detail, kind, team) {
    clearTimeout(callTimer);
    callout.hidden = true;
    // A later score gets a fresh entrance even if the previous call is visible.
    callout.replaceChildren(element("span", "", detail), element("strong", "", label));
    callout.dataset.kind = kind;
    callout.dataset.team = String(team ?? "");
    callout.hidden = false;
    callTimer = setTimeout(() => { callout.hidden = true; }, kind === "goal" ? 2600 : 1250);
  }

  function drawLineup() {
    const teams = config.teams || {};
    const numbers = config.player_numbers || {};
    const profile = club?.profile();
    const key = JSON.stringify([teams, numbers, seat, config.quick_game.duration_s, profile]);
    if (key === lineupKey) return;
    lineupKey = key;
    $("[data-format]").textContent = `${Object.keys(teams).length / 2} 对 ${Object.keys(teams).length / 2}  ·  ${clockText(config.quick_game.duration_s)}`;
    const rows = teamNames.map((_, i) => {
      const row = element("section", `md-roster md-side-${i}`);
      row.append(teamBrand("h3", i));
      for (const key of Object.keys(teams).filter(key => teams[key] === i + 1)
        .sort((a, b) => (numbers[a] ?? 0) - (numbers[b] ?? 0))) {
        const player = element("div", key === seat ? "md-member md-you" : "md-member");
        player.append(element("b", "", numbers[key] == null ? key : String(numbers[key]).padStart(2, "0")),
          element("span", "", key === seat ? profile?.playerName || "你" : "电脑球员"));
        row.append(player);
      }
      return row;
    });
    $(".md-lineup").replaceChildren(rows[0], element("span", "md-vs", "VS"), rows[1]);
  }

  function drawFinal(state, note = "正在读取比赛统计…") {
    const { match } = observation;
    const side = config.teams[seat] - 1;
    const score = match.score;
    const difference = score[side] - score[1 - side];
    const title = $("#md-final-title");
    title.textContent = difference > 0 ? "胜利" : difference < 0 ? "落败" : "平局";
    final.dataset.outcome = difference > 0 ? "win" : difference < 0 ? "loss" : "draw";
    $(".md-scoreline").replaceChildren(
      teamBrand("span", 0, "md-side-0"), element("strong", "md-score", scoreText(score)),
      teamBrand("span", 1, "md-side-1"));
    const stats = $(".md-stats"), clips = $(".md-clips");
    stats.replaceChildren();
    clips.replaceChildren();
    const summaries = touchSummary(state?.stats?.touches, config.teams, seat);
    if (!summaries) {
      stats.append(element("span", "md-empty", note));
    } else {
      const { personal, sides } = summaries;
      const personalStats = element("div", "md-personal");
      const number = config.player_numbers?.[seat];
      personalStats.append(element("span", "", `我的触球 · ${teamName(side)}${number == null ? "" : ` ${number} 号`}`),
        element("b", "", personal ?? "—"));
      const matchStats = element("div", "md-totals");
      matchStats.append(element("b", "md-side-0", sides[0] ?? "—"), element("span", "", "全队触球"),
        element("b", "md-side-1", sides[1] ?? "—"));
      const ratio = element("div", "md-touch-bar");
      ratio.setAttribute("aria-hidden", "true");
      if (sides.every(n => n !== null) && sides[0] + sides[1] > 0) {
        ratio.style.setProperty("--share", `${100 * sides[0] / (sides[0] + sides[1])}%`);
      } else ratio.hidden = true;
      const outs = state.stats.outs;
      const summary = [clockText(match.clock_s), Number.isInteger(outs) ? `全场出界 ${outs} 次` : ""]
        .filter(Boolean).join("　·　");
      stats.append(personalStats, matchStats, ratio, element("small", "md-empty", summary));
    }
    for (const clip of (state?.stats?.highlights || []).slice().reverse()) {
      const button = element("button", "md-clip");
      button.type = "button";
      button.append(element("span", "", clockText(clip.clock)),
        element("strong", "", clipTitle(clip)),
        element("span", "", `${scoreText(clip.score)}　▶`));
      button.onclick = async () => {
        final.querySelector(".md-message").textContent = "";
        if (stateSource?.signal.aborted || screenName !== "result") return;
        button.disabled = true;
        if (!await showClip(clip, state.game, true) && screenName === "result" && button.isConnected) {
          final.querySelector(".md-message").textContent = "这个回放片段暂时无法播放。";
          button.focus({ preventScroll: true });
        }
        button.disabled = false;
      };
      clips.append(button);
    }
    if (!clips.children.length) clips.append(element("span", "md-empty",
      state?.stats ? "本场没有录到进球或角球。" : "暂无可播放片段。"));
  }

  async function matchState(signal) {
    const response = await fetch("/api/match/state", { signal, cache: "no-store" });
    if (!response.ok) throw Error(`match state ${response.status}`);
    return response.json();
  }

  function stopClip(restore = false) {
    clipSource?.abort();
    clipSource = null;
    cancelAnimationFrame(replayFrame);
    const restoreFocus = replay.contains(document.activeElement);
    replayScene?.detach();
    replayScene = null;
    replay.hidden = true;
    if (restore && screenName === "archive") {
      setScreen("result");
      focusDefault();
    } else if (restore && restoreFocus) fieldFocus?.();
  }

  async function showClip(clip, sceneConfig, archive = false, generation) {
    if (!sceneConfig || clip.id == null) return false;
    stopClip();
    const controller = clipSource = new AbortController();
    const { signal } = controller;
    const valid = () => !signal.aborted && screenName === (archive ? "result" : "live");
    try {
      const [response, { Arena }] = await Promise.all([
        fetch(`/api/game/clip/${encodeURIComponent(clip.id)}`, { signal, cache: "no-store" }),
        import("./arena.js"),
      ]);
      if (!response.ok) throw Error(`clip ${response.status}`);
      const data = await response.json();
      const frames = recordedFrames(data.frames, generation);
      if (!valid() || frames.length < 2) return false;
      const quality = archive && settings.quality === "high" ? "balanced" : "lite";
      const renderer = replayScene = new Arena(picture, null, () => {}, {
        quality, shadows: false, standFocus: false, finish: settings.finish || "silver", clubKit: settings.clubKit,
        fps: 45, distance: 10, angle: 38, smoothing: 90, reduced: Boolean(settings.reduced),
      });
      await renderer.attach(null, null, sceneConfig, { invalidate() {} });
      if (!valid()) {
        if (clipSource === controller) stopClip();
        return false;
      }
      if (!renderer.rig) throw Error("clip rig unavailable");
      renderer.setCamera("auto");
      const end = frames.at(-1).sim_time;
      const start = archive ? frames[0].sim_time : Math.max(frames[0].sim_time, end - 2.4);
      const speed = archive ? 0.75 : 0.65;
      const started = performance.now();
      replay.dataset.archive = String(archive);
      $(".md-replay-tag").textContent = archive ? "精彩回看" : "即时慢放";
      $(".md-replay strong").textContent = `${clipTitle(clip)}　${speed}×`;
      $(".md-replay button").textContent = archive ? "返回结算" : "跳过";
      if (archive) setScreen("archive");
      replay.hidden = false;
      if (archive) $(".md-replay button").focus({ preventScroll: true });
      let renderedAt = -Infinity;
      function draw(now) {
        if (signal.aborted) return;
        if (now - renderedAt < 30) {
          replayFrame = requestAnimationFrame(draw);
          return;
        }
        renderedAt = now;
        const seconds = (now - started) / 1000;
        const time = Math.min(end, start + speed * seconds);
        renderer.latest = renderer.replay = atTime(frames, time);
        renderer.render(now);
        $(".md-replay progress").value = (time - start) / (end - start);
        if (renderer.status === "error" || seconds > (end - start) / speed + .55)
          stopClip(true);
        else replayFrame = requestAnimationFrame(draw);
      }
      replayFrame = requestAnimationFrame(draw);
      return true;
    } catch {
      if (clipSource === controller) stopClip(true);
      return false;
    } finally {
      if (clipSource === controller && replay.hidden) stopClip();
    }
  }

  function queryState() {
    stateSource?.abort();
    stateSource = new AbortController();
    return stateSource.signal;
  }

  async function goalReplay(goal, generation) {
    if (settings.reduced) return;
    const signal = queryState();
    try {
      for (let i = 0; i < 3; i++) {
        const state = await matchState(signal);
        if (signal.aborted || screenName !== "live") return;
        const clip = state.generation >= generation && matchingGoal(state.stats?.highlights, goal);
        if (clip) {
          await showClip(clip, state.game, false, generation);
          return;
        }
        // Player observations may reach the page one tick before the spectator snapshot.
        if (i < 2) await new Promise(resolve => setTimeout(resolve, 100));
        if (signal.aborted) return;
      }
    } catch { /* The score call remains visible if a replay is unavailable. */ }
  }

  async function showResult(generation) {
    stopClip();
    clearTimeout(callTimer);
    callout.hidden = true;
    showMessage("");
    recordResult();
    drawFinal();
    setScreen("result");
    const signal = queryState();
    try {
      for (let i = 0; i < 3; i++) {
        const state = await matchState(signal);
        if (signal.aborted || observation.generation !== generation || screenName !== "result") return;
        if (state.generation === generation && state.phase === "finished") {
          recordResult(state);
          drawFinal(state);
          return;
        }
        if (i < 2) await new Promise(resolve => setTimeout(resolve, 125));
        if (signal.aborted) return;
      }
    } catch { /* Keep the authoritative score available without the stats. */ }
    if (!signal.aborted && screenName === "result") drawFinal(null, "比赛统计暂不可用。");
  }

  function showMessage(text) {
    for (const node of root.querySelectorAll(".md-message")) node.textContent = text;
  }

  async function requestPlay() {
    if (!observation || pending || !["lineup", "result"].includes(screenName)) return;
    const generation = observation.generation, rematch = observation.match.phase === "finished";
    const request = pending = {};
    for (const button of root.querySelectorAll("[data-play]")) button.disabled = true;
    showMessage(rematch ? "正在重置球场…" : "正在准备开球…");
    try {
      if (await play({ generation, rematch }) === false) throw Error("kickoff rejected");
      if (pending === request && screenName !== "live") showMessage("正在同步比赛…");
    } catch {
      if (pending === request) showMessage("暂时无法开球，请再试一次。");
    } finally {
      if (pending === request) {
        pending = null;
        for (const button of root.querySelectorAll("[data-play]")) button.disabled = false;
        if (!screen.hidden && !root.contains(document.activeElement)) focusDefault();
      }
    }
  }

  function reset() {
    stopClip();
    stateSource?.abort();
    clearTimeout(callTimer);
    callout.hidden = true;
    config = seat = observation = pending = null;
    sessionPlayed = false;
    setScreen(null);
    root.hidden = true;
    host.classList.remove("quick-matchday");
    for (const button of root.querySelectorAll("[data-play]")) button.disabled = false;
    showMessage("");
  }

  function keys(event) {
    if (root.hidden || document.querySelector("dialog[open]")) return;
    if (event.key === "Escape" && !replay.hidden) {
      event.preventDefault();
      event.stopPropagation();
      stopClip(true);
    } else if (!screen.hidden && ["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) {
      event.preventDefault();
      event.stopPropagation();
      moveFocus(event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 1);
    }
  }

  function moveFocus(step) {
    const section = screenName === "result" ? final : intro;
    const buttons = [...section.querySelectorAll("button:not(:disabled)")];
    if (!buttons.length) return;
    const index = buttons.indexOf(document.activeElement);
    const next = index < 0 ? 0 : (index + step + buttons.length) % buttons.length;
    buttons[next].focus({ preventScroll: true });
  }

  for (const button of root.querySelectorAll("[data-play]")) button.onclick = requestPlay;
  for (const button of root.querySelectorAll("[data-exit]")) button.onclick = () => exit();
  $(".md-replay button").onclick = () => stopClip(true);
  window.addEventListener("keydown", keys, true);

  return {
    get active() { return !root.hidden; },
    get blocking() { return !root.hidden && ["lineup", "result", "archive"].includes(screenName); },
    connect(nextConfig, nextSeat) {
      reset();
      if (!nextConfig?.quick_game) return;
      config = nextConfig;
      seat = nextSeat;
      drawLineup();
      root.hidden = false;
      host.classList.add("quick-matchday");
    },
    observe(obs) {
      if (!config) return;
      const previous = observation;
      observation = obs;
      if (newRound(previous, obs)) {
        stateSource?.abort();
        stopClip();
        clearTimeout(callTimer);
        callout.hidden = true;
      }
      const moment = liveMoment(previous, obs);
      if (obs.match.phase === "finished") {
        if (!sessionPlayed) setScreen("lineup");
        else if (moment?.kind === "finish") void showResult(obs.generation);
      } else if (obs.match.phase === "play") {
        const leftScreen = !screen.hidden;
        sessionPlayed = true;
        setScreen("live");
        if (leftScreen) fieldFocus?.();
        if (moment?.kind === "kickoff" && obs.match.clock_s < 2) {
          showMessage("");
          liveCall("开球", clockText(config.quick_game.duration_s), "kickoff");
        } else if (moment?.kind === "goal") {
          stopClip();
          liveCall("进球", `${teamName(moment.team)}　${scoreText(moment.score)}`, "goal", moment.team);
          void goalReplay(moment, obs.generation);
        }
      } else if (!sessionPlayed) {
        setScreen("lineup");
      }
    },
    menu(pad) {
      const now = Array.from(pad?.buttons || [], button => Boolean(button?.pressed));
      const edge = i => padIndex === pad?.index && now[i] && !padDown[i];
      const a = edge(0), b = edge(1), skip = edge(11);
      const step = edge(12) || edge(14) ? -1 : edge(13) || edge(15) ? 1 : 0;
      padIndex = pad?.index;
      padDown = now;
      if (root.hidden || document.querySelector("dialog[open]")) return false;
      if (document.hidden || !document.hasFocus()) return this.blocking;
      if (screenName === "archive") {
        if (a || b || skip) stopClip(true);
        return true;
      }
      if (this.blocking) {
        if (step) moveFocus(step);
        else if (a) {
          if (!root.contains(document.activeElement)) focusDefault();
          else document.activeElement.click();
        } else if (b && !pending) exit();
        return true;
      }
      if (!replay.hidden && skip) stopClip(true);
      return false;
    },
    reset,
  };
}
