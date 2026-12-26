const MAX_POSE_GAP = .12;
const POSE_GAP_EPSILON = 1e-8;
const samePoseInterval = (a, b) => a.generation === b.generation &&
  b.sim_time >= a.sim_time && b.sim_time - a.sim_time <= MAX_POSE_GAP + POSE_GAP_EPSILON;
const positionJump = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]) > 1;
const discontinuous = (a, b) => Boolean(a) !== Boolean(b) ||
  (a && (a.length !== b.length || positionJump(a, b)));
const changedPoses = (a, b) => discontinuous(a.ball, b.ball) ||
  Object.keys({ ...a.poses, ...b.poses }).some(id => discontinuous(a.poses[id], b.poses[id]));

// Live poses snap to the newest sample at a restart, a long stall or a placement.
export function samplePose(previous, next, amount, poseQuaternions) {
  const poses = {};
  const blend = previous && samePoseInterval(previous, next) && amount < 1;
  function pose(a, b, quaternionOffsets) {
    if (!blend || !a || !b || discontinuous(a, b)) return b;
    // WXYZ quaternions q and -q describe the same rotation.
    const result = b.map((x, i) => a[i] * (1 - amount) + x * amount);
    function rotation(start) {
      let dot = 0;
      for (let i = start; i < start + 4; i++) dot += a[i] * b[i];
      if (dot < 0) {
        for (let i = start; i < start + 4; i++) result[i] = a[i] * (1 - amount) - b[i] * amount;
      }
      const length = Math.hypot(result[start], result[start+1], result[start+2], result[start+3]) || 1;
      for (let i = start; i < start + 4; i++) result[i] /= length;
    }
    rotation(3);
    for (const start of quaternionOffsets ?? []) rotation(start);
    return result;
  }
  for (const [robotId, q] of Object.entries(next.poses)) poses[robotId] = pose(previous?.poses[robotId], q, poseQuaternions?.[robotId]);
  return { ...next, poses, ball: pose(previous?.ball, next.ball) };
}

export function atTime(frames, time, poseQuaternions) {
  const end = frames.findIndex(frame => frame.sim_time >= time);
  if (end <= 0) return end === 0 ? frames[0] : frames.at(-1);
  const a = frames[end - 1], b = frames[end];
  if (time === b.sim_time) return b;
  // A seek before a discontinuity still belongs to the preceding recorded state.
  if (!samePoseInterval(a, b) || a.half !== b.half || a.blue_defends !== b.blue_defends ||
      changedPoses(a, b)) return a;
  const amount = (time - a.sim_time) / (b.sim_time - a.sim_time);
  const { poses, ball } = samplePose(a, b, amount, poseQuaternions);
  const sample = { ...a, sim_time: time, poses, ball };
  if (Number.isFinite(a.clock) && Number.isFinite(b.clock)) sample.clock = a.clock + (b.clock - a.clock) * amount;
  if (sample.recorded === true) sample.recorded = false;
  return sample;
}

// The spectator stream contains sampled poses, not every physical step.
// Keep enough samples for Studio's trace window without retaining a whole match.
const WATCH_TIME_EPSILON = .0000051;

export class StudioPoseHistory {
  constructor() { this.frames = []; }

  clear() { this.frames.length = 0; }

  capture(frame) {
    const frames = this.frames, latest = frames.at(-1);
    if (!Number.isFinite(frame.sim_time) || !Number.isSafeInteger(frame.generation)) return;
    const reset = latest && (frame.sim_time < latest.sim_time || frame.generation < latest.generation);
    if (reset) this.clear();
    else if (latest?.sim_time === frame.sim_time && latest.generation === frame.generation) frames.pop();
    frames.push(frame);
    while (frames.length && (frames.length > 3000 || frame.sim_time - frames[0].sim_time > 60)) {
      const time = frames.shift().sim_time;
      // Drop both sides if rounding could put them at the same requested instant.
      while (frames[0]?.sim_time - time <= 2 * WATCH_TIME_EPSILON) frames.shift();
    }
    return reset ? "reset" : latest && latest.generation !== frame.generation ? "generation" : undefined;
  }

  at(time, generation, poseQuaternions) {
    const frames = this.frames;
    const latest = frames.at(-1);
    if (!latest) return { status: "waiting" };
    if (time < frames[0].sim_time - WATCH_TIME_EPSILON) return { status: "unavailable", reason: "outside-window" };
    if (time > latest.sim_time + WATCH_TIME_EPSILON) {
      return generation !== undefined && generation < latest.generation
        ? { status: "unavailable", reason: "generation" }
        : { status: "waiting" };
    }

    let low = 0, high = frames.length;
    while (low < high) {
      const mid = Math.floor((low + high) / 2);
      if (frames[mid].sim_time < time - WATCH_TIME_EPSILON) low = mid + 1;
      else high = mid;
    }
    const first = low;
    let frame;
    while (frames[low]?.sim_time <= time + WATCH_TIME_EPSILON) {
      const candidate = frames[low];
      if (generation === undefined && frame && candidate.generation !== frame.generation) {
        return { status: "unavailable", reason: "ambiguous-generation" };
      }
      if (generation === undefined || candidate.generation === generation) frame = candidate;
      low++;
    }
    if (frame) return { status: "shown", frame };
    const previous = frames[low - 1], next = frames[low];
    if (low !== first || !previous || !next || previous.generation !== next.generation ||
        (generation !== undefined && previous.generation !== generation)) {
      return { status: "unavailable", reason: "generation" };
    }
    if (!samePoseInterval(previous, next) ||
        next.half !== previous.half || next.blue_defends !== previous.blue_defends ||
        changedPoses(previous, next)) {
      return { status: "unavailable", reason: "missing-frame" };
    }
    return { status: "shown", frame: atTime([previous, next], time, poseQuaternions) };
  }
}

export class FrameBudget {
  constructor() {
    this.scale = 1;
    this.frames = [];
    this.fps = this.p95 = 0;
  }
  measure(dt, adaptive, target) {
    if (!(dt > 0 && dt < 500)) return;
    this.frames.push(dt);
    if (this.frames.length < 60) return;
    const values = this.frames.sort((a, b) => a - b);
    this.fps = Math.round(60000 / values.reduce((a, b) => a + b, 0));
    this.p95 = values[56];
    if (adaptive) {
      if (this.fps < .85 * target) this.scale = Math.max(.55, this.scale - .12);
      else if (this.fps >= .97 * target && this.p95 < 1250 / target)
        this.scale = Math.min(1, this.scale + .04);
    }
    this.frames = [];
  }
}

export async function readPoses(token, signal, receive) {
  const headers = token ? { Authorization: `Bearer ${token}` } : {};
  const response = await fetch("/api/game/watch", { signal, headers });
  if (!response.ok) throw Error(`HTTP ${response.status}`);
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let rest = "";
  while (!signal.aborted) {
    const { value, done } = await reader.read();
    if (done) throw Error("stream ended");
    const lines = (rest + value).split("\n");
    rest = lines.pop();
    for (const line of lines) {
      if (line.trim()) receive(JSON.parse(line));
    }
  }
}

// Bound the contribution of a stalled frame so resuming a hidden tab does not
// make the follow camera jump immediately to a new target.
export function cameraSmoothingAlpha(dt, smoothing, snap = false) {
  if (snap) return 1;
  return 1 - Math.exp(-Math.min(100, Math.max(0, dt)) / (smoothing + 1));
}
