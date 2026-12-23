import { preferences } from "./settings.js";

const setPlays = new Map([
  ["throw_in", "界外球"], ["corner", "角球"], ["goal_kick", "球门球"],
  ["free_kick", "任意球"], ["direct_free_kick", "直接任意球"], ["indirect_free_kick", "间接任意球"],
  ["penalty_kick", "点球"], ["penalty", "点球"], ["dropped_ball", "坠球"], ["kickoff", "开球"],
]);
const reasons = new Map([
  ["touch_line", "球越过边线"], ["goal_line_wide", "球越过底线"],
  ["manual", "裁判台判罚"], ["foul", "犯规"], ["pushing", "推人犯规"],
  ["player_pushing", "推人犯规"], ["ball_holding", "持球违例"],
]);
const teamName = index => index === 0 ? "蓝方" : index === 1 ? "红方" : "";

function describeNotice(notice, match, player) {
  const side = teamName(notice.team);
  const reason = reasons.get(notice.detail);
  if (notice.kind === "penalize" || notice.kind === "unpenalize") {
    const number = match.player_numbers?.[notice.seat];
    const own = player?.seat === notice.seat;
    const who = own ? "你" : number == null ? `${side}球员` : `${side} ${number} 号`;
    const action = notice.kind === "penalize" ? "被判罚" : own ? "的判罚已解除" : "判罚已解除";
    return [`${who}${action}${reason ? ` · ${reason}` : ""}`, notice.team];
  }
  const call = setPlays.get(notice.kind);
  if (call && notice.kind !== "kickoff") {
    return [[call, side ? `${side}球权` : "", reason].filter(Boolean).join(" · "), notice.team];
  }
  return null;
}

function whyBlocked(match, player) {
  if (!player) return "";
  if (match.phase === "finished") return "";
  if (match.penalty != null) {
    const reason = reasons.get(match.penalty);
    return `受罚 · 等待解禁${reason ? `（${reason}）` : ""}`;
  }
  if (match.paused) return "比赛暂停 · 暂不能操作";
  if (match.phase !== "play") return "等待开球 · 暂不能操作";
  if (player.self?.fallen) return "机器人倒地 · 等待起身";
  if (!match.can_act) {
    const owner = teamName(match.set_play_team);
    const call = setPlays.get(match.set_play);
    return owner && call ? `等待${owner}${call} · 暂不能操作` : "裁判限制 · 暂不能操作";
  }
  return "";
}

export function presentation(host) {
  const banner = document.createElement("div");
  banner.className = "match-banner";
  banner.hidden = true;
  banner.setAttribute("role", "status");
  const controlStatus = document.createElement("div");
  controlStatus.className = "match-control-status";
  controlStatus.hidden = true;
  controlStatus.setAttribute("role", "status");
  host.append(banner, controlStatus);
  let audio, previous, touches, hide, lastNotice = 0;
  let pending = [];
  function unlock() {
    if (!window.AudioContext || !preferences.volume) return;
    audio ||= new AudioContext();
    if (audio.state === "suspended") audio.resume().catch(() => {});
  }
  window.addEventListener("pointerdown", unlock);
  window.addEventListener("keydown", unlock);
  function tone(hz, end, delay, length, gain) {
    if (audio?.state !== "running" || !preferences.volume || document.hidden) return;
    const oscillator = audio.createOscillator(), volume = audio.createGain();
    const start = audio.currentTime + delay;
    oscillator.frequency.setValueAtTime(hz, start);
    oscillator.frequency.exponentialRampToValueAtTime(end, start + length);
    volume.gain.setValueAtTime(.0001, start);
    volume.gain.exponentialRampToValueAtTime(gain * preferences.volume / 100, start + .008);
    volume.gain.exponentialRampToValueAtTime(.0001, start + length);
    oscillator.connect(volume).connect(audio.destination);
    oscillator.start(start); oscillator.stop(start + length);
  }
  function pulse(power, duration) {
    if (!preferences.vibration || !document.hasFocus() || document.hidden || document.querySelector("dialog[open]")) return;
    try {
      const actuator = Array.from(navigator.getGamepads?.() || []).find(p => p?.connected && p.mapping === "standard")?.vibrationActuator;
      actuator?.playEffect?.("dual-rumble", { duration, weakMagnitude: power, strongMagnitude: power * .6 })?.catch(() => {});
    } catch { /* Vibration is optional on standard controllers. */ }
  }
  function show(message, team, kind = "") {
    clearTimeout(hide);
    banner.textContent = message;
    banner.dataset.side = team ?? "";
    banner.dataset.kind = kind;
    banner.hidden = false;
    hide = setTimeout(() => {
      banner.hidden = true;
      showNotices();
    }, kind === "referee" ? 2500 : 1900);
  }
  function showNotices() {
    if (!pending.length) return;
    const visible = pending.splice(0, 2);
    const side = visible.every(({ team }) => team === visible[0].team) ? visible[0].team : null;
    show(visible.map(({ label }) => label).join(" / "), side, "referee");
  }
  return {
    reset() {
      previous = touches = undefined;
      lastNotice = 0;
      pending = [];
      clearTimeout(hide);
      banner.hidden = controlStatus.hidden = true;
    },
    touch(count) {
      if (count > touches) {
        tone(172, 43, 0, .115, .65);
        tone(420, 120, 0, .045, .22);
        pulse(.55, 90);
      }
      touches = count;
    },
    match(match, player) {
      const old = previous;
      if (old && match.generation < old.generation) return;
      previous = match;
      const blocked = whyBlocked(match, player);
      if (controlStatus.textContent !== blocked) controlStatus.textContent = blocked;
      controlStatus.hidden = !blocked;
      if (old && (match.phase === "initial" ||
        (match.generation !== old.generation && banner.dataset.kind === "referee"))) {
        clearTimeout(hide);
        banner.hidden = true;
      }
      const history = match.referee_notices ?? [];
      // A cleared report history means we changed episodes while a notice
      // was waiting behind a higher-priority goal or finish announcement.
      pending = pending.filter(({ seq }) => history.some(notice => notice.seq === seq));
      for (const notice of history) {
        if (notice.seq <= lastNotice) continue;
        lastNotice = notice.seq;
        if (!old || notice.generation < old.generation || notice.generation > match.generation) continue;
        const call = describeNotice(notice, match, player);
        if (call) pending.push({ seq: notice.seq, label: call[0], team: call[1] });
      }
      if (!old) return;
      const goal = match.score.findIndex((n, i) => n > old.score[i]);
      if (goal >= 0) {
        show(`${goal ? "红方" : "蓝方"}进球  ${match.score.join(" : ")}`, goal, "priority");
        [392, 494, 587, 784].forEach((f, i) => tone(f, f, i * .09, .44, .25));
      } else if (match.phase === "finished" && old.phase !== "finished") {
        show(`终场  ${match.score.join(" : ")}`, null, "priority");
        [0, .18, .36].forEach(delay => tone(2100, 1800, delay, .21, .13));
      } else if (pending.length) {
        if (banner.hidden || !banner.dataset.kind) showNotices();
      } else if (match.phase === "play" && !match.paused && (old.phase !== "play" || old.paused)) {
        show(old.paused ? "比赛继续" : "开球");
        tone(1680, 2220, 0, .25, .16);
      } else if (match.paused && !old.paused) show("比赛暂停");
    },
  };
}
