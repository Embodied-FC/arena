import { frameAtPose, metadata, withPrevious, xy } from "./common.js";

function liveSnapshot(state) {
  const meta = metadata(state);
  const { robots, sim_time_s: t, generation, phase, paused, score, penalties, playtest_clock: clock,
    restrict_set_play: restricted, set_play_team: setPlayTeam } = state || {};
  if (!meta || !Array.isArray(score) || !Number.isFinite(state.clock_s) ||
      typeof phase !== "string" || !robots || typeof robots !== "object") return null;
  const frozen = phase === "play" && paused && !clock;
  const restartSide = restricted && (setPlayTeam === 0 || setPlayTeam === 1) &&
    Object.values(meta.teams).includes(setPlayTeam + 1) ? setPlayTeam + 1 : null;
  const frame = frameAtPose(meta, robots, t, generation, (robot, robotId) => robot && ({
    pose: [robot.x, robot.y, robot.yaw],
    upright: Number.isFinite(robot.upright_cos) && robot.upright_cos >= .55,
    // For a referee freeze, assess the stopped positions as they would be
    // played on resume. A Playtest clock pause already preserves the rules.
    can_act: !frozen && typeof robot.can_act === "boolean" ? robot.can_act
      : phase === "play" && !Object.hasOwn(penalties || {}, robotId) &&
        (restartSide === null || meta.teams[robotId] === restartSide),
  }));
  if (!frame) return null;
  frame.ball = xy(state.ball);
  return { ...meta, frame, source: "live", phase, paused: Boolean(paused || clock?.paused),
    score: score.slice(0, 2) };
}

// The spectator page owns the existing authenticated poll. No second network
// stream is opened here, and no player endpoint is used for layer data.
export function makeLiveSource() {
  let stamp, history = [];
  return {
    update(state) {
      const snapshot = liveSnapshot(state);
      if (!snapshot) {
        this.reset();
        return null;
      }
      const { field, teams, half, blue_defends: blueDefends, frame } = snapshot;
      const key = JSON.stringify([field, teams, half, blueDefends, frame.generation]);
      if (stamp !== key || frame.t < history.at(-1)?.t) history = [];
      stamp = key;
      // Repeated polls while paused must not create a zero-duration predecessor.
      // Keep a short window so a faster poll can still supply a usable baseline.
      if (frame.t === history.at(-1)?.t) history[history.length - 1] = frame;
      else history.push(frame);
      while (history.length > 1 && frame.t - history[0].t > .16 + 1e-8) history.shift();
      const previous = history.findLast(old => frame.t - old.t >= .04 - 1e-8);
      return withPrevious(snapshot, previous);
    },
    reset() {
      stamp = undefined;
      history = [];
    },
  };
}
