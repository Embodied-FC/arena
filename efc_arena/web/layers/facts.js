const historySeconds = 30, trailSeconds = 8, maxSamples = 4096;
const maxGap = .5, maxPath = 128;
const group = (id, label, entries, reason) => ({ id, label, entries, ...(!entries.length && { reason }) });
const coordinate = n => Number.isFinite(n) && Math.abs(n) <= 1000;
const isPoint = point => Array.isArray(point) && coordinate(point[0]) && coordinate(point[1]);
const xy = point => isPoint(point) ? [point[0], point[1]] : null;
const samePoint = (a, b) => a[0] === b[0] && a[1] === b[1];
const halfOf = (value, fallback = 1) => value === 1 || value === 2 ? value : fallback;
const timeOf = (sample, packed) => packed ? sample?.sim_time : sample?.t;
const physicsTime = ({ sample, t }) => Number.isFinite(sample.sim_time_s) ? sample.sim_time_s : t;
const playerOf = (sample, id) => Object.hasOwn(sample?.players || {}, id) ? sample.players[id] : null;
const packedPose = (sample, id) => Object.hasOwn(sample?.poses || {}, id) ? sample.poses[id] : null;
const sameScope = (sample, frame, half, fallbackHalf) =>
  sample?.generation === frame.generation && halfOf(sample.half, fallbackHalf) === half;

// A replay cursor can move independently of the live stream and may sit
// between packed keyframes. Only consume a chronological prefix at the cursor.
function windowAt(samples, index, now, half, fallbackHalf, packed) {
  const oldest = now.t - historySeconds, window = [];
  let later, laterPhysics;
  for (let i = index; i >= 0 && index - i < maxSamples; --i) {
    const sample = samples[i], t = timeOf(sample, packed);
    const valid = sameScope(sample, now, half, fallbackHalf) && Number.isFinite(t) &&
      (!packed || !Object.hasOwn(sample, "ground_polygon"));
    if (later === undefined && packed && (!valid || t > now.t)) continue;
    if (!valid || t > now.t || t < oldest || t > later) break;
    if (t === later) continue;
    const physical = physicsTime({ sample, t });
    if (physical > laterPhysics) break;
    later = t;
    laterPhysics = physical;
    window.push({ sample, t });
  }
  return window.reverse();
}

function makeGrid(field) {
  const { length, width } = field;
  const cellSize = Math.max(.65, Math.max(length, width) / 32);
  const cols = Math.max(1, Math.min(32, Math.ceil(length / cellSize)));
  const rows = Math.max(1, Math.min(32, Math.ceil(width / cellSize)));
  const values = Array(cols * rows).fill(0);
  return {
    value: { width: cols, height: rows, values },
    add(point, weight = 1) {
      if (!isPoint(point) || Math.abs(point[0]) > length / 2 || Math.abs(point[1]) > width / 2) return;
      const x = Math.min(cols - 1, Math.floor((point[0] / length + .5) * cols));
      const y = Math.min(rows - 1, Math.floor((point[1] / width + .5) * rows));
      values[y * cols + x] += weight;
    },
    entries() {
      return values.some(v => v > 0) ? [{ type: "heatmap", value: this.value }] : [];
    },
  };
}

function activity(window, field, ids, packed) {
  const grid = makeGrid(field);
  for (let i = 1; i < window.length; ++i) {
    const { sample, t } = window[i - 1], duration = window[i].t - t;
    // Do not treat a missing interval as time spent at the last known position.
    if (duration > maxGap) continue;
    for (const id of ids) {
      const pose = packed ? packedPose(sample, id) : playerOf(sample, id)?.pose;
      grid.add(pose, duration);
    }
  }
  return grid.entries();
}

function pathEntry(points) {
  if (points.length > maxPath) {
    const last = points.length - 1;
    points = Array.from({ length: maxPath }, (_, i) => points[Math.round(i * last / (maxPath - 1))]);
  }
  return { type: "trajectory", value: points };
}

function ballTrail(window, now) {
  const entries = [];
  let points = [], previous;
  const endPath = () => {
    if (points.length > 1) entries.push(pathEntry(points));
    points = [];
  };
  for (const row of window) {
    if (now.t - row.t > trailSeconds) continue;
    const point = xy(row.sample.ball), score = row.sample.score, oldScore = previous?.sample.score;
    if (!point || (previous && (row.t - previous.t > maxGap ||
        (Array.isArray(score) && Array.isArray(oldScore) && !samePoint(score, oldScore))))) endPath();
    if (point && (!points.length || !samePoint(point, points.at(-1)))) points.push(point);
    previous = row;
  }
  endPath();
  return entries;
}

function touchMap(window, now, half, field, ids) {
  const grid = makeGrid(field), seen = new Map();
  // Legacy analysis frames use a control clock, while contacts use the
  // physics clock. New recordings carry both on the same sample.
  const current = window.at(-1);
  const cursorTime = current ? physicsTime(current) : now.t;
  let available = false;
  for (const row of window) {
    const { sample } = row, t = physicsTime(row);
    if (!Array.isArray(sample.ball_touches)) continue;
    available = true;
    for (const touch of sample.ball_touches) {
      const at = touch?.sim_time_s, id = touch?.robot_id;
      if (!Number.isFinite(at) || at > t || at > cursorTime || cursorTime - at > historySeconds ||
          !ids.includes(id) ||
          (touch.generation !== undefined && touch.generation !== now.generation) ||
          (touch.half !== undefined && touch.half !== half)) continue;
      let times = seen.get(id);
      if (times?.has(at) || !isPoint(touch.position)) continue;
      if (!times) seen.set(id, times = new Set());
      times.add(at);
      grid.add(touch.position);
    }
  }
  return group("touches", "触球分布", grid.entries(), available
    ? "最近 30 秒没有场内触球记录" : "此数据源未提供触球位置");
}

function visionPath(polygon) {
  // The position of a player's body does not define a camera footprint.
  if (!Array.isArray(polygon) || polygon.length < 3 || polygon.length > maxPath - 1) return null;
  const points = polygon.map(xy);
  if (points.includes(null)) return null;
  if (!samePoint(points[0], points.at(-1))) points.push(points[0]);
  return points.length >= 4 ? pathEntry(points) : null;
}

export function recordedVision(frame, player) {
  const { observation, exposure } = player ?? {};
  const now = physicsTime({ sample: frame, t: frame.t });
  for (const source of [observation, exposure]) {
    if (source?.generation !== undefined && source.generation !== frame.generation) return null;
    if (source?.sim_time !== undefined &&
        (!Number.isFinite(source.sim_time) || source.sim_time > now + 1e-6)) return null;
  }
  return visionPath(player?.vision);
}

export function createFacts() {
  let live = [];
  const reset = () => { live = []; };
  return {
    reset,
    update(snapshot, state) {
      const frame = snapshot?.frame;
      if (!Number.isFinite(frame?.t) || !Number.isSafeInteger(frame.generation)) {
        reset();
        return;
      }
      const half = halfOf(snapshot.half), previous = live.at(-1);
      if (previous && (!sameScope(previous, frame, half, 1) || previous.t > frame.t)) reset();
      const sample = { ...frame, half, score: snapshot.score };
      if ((state?.generation === undefined || state.generation === frame.generation) &&
          (state?.half === undefined || state.half === half) &&
          (state?.sim_time_s === undefined || state.sim_time_s === frame.t)) sample.ball_touches = state?.ball_touches;
      if (previous?.t === frame.t && live.length) live[live.length - 1] = sample;
      else live.push(sample);
      // Retain only the part of the live stream that this view can read.
      let first = Math.max(0, live.length - maxSamples);
      while (first < live.length && frame.t - live[first].t > historySeconds) ++first;
      if (first) live = live.slice(first);
    },
    entries(snapshot, { robotId, recording, index, poses, vision, local } = {}) {
      const { frame, field, teams = {} } = snapshot || {};
      if (!Number.isFinite(frame?.t) || !Number.isSafeInteger(frame.generation) ||
          !Number.isFinite(field?.length) || field.length <= 0 ||
          !Number.isFinite(field?.width) || field.width <= 0) return [];
      const half = halfOf(snapshot.half), ids = !local && !robotId
        ? Object.keys(teams) : Object.hasOwn(teams, robotId) ? [robotId] : [];
      // Referee-only live samples are kept apart from the public pose history.
      const fallbackHalf = halfOf(recording?.half), archived = recording?.frames[index];
      const sight = group("sight", "相机视野", recording
        ? sameScope(archived, frame, half, fallbackHalf) && archived.t <= frame.t
          ? ids.map(id => recordedVision(archived, playerOf(archived, id))).filter(Boolean) : []
        : ids.length && robotId ? [visionPath(vision)].filter(Boolean) : [],
      "当前帧没有相机覆盖范围");
      if (local) return [sight];
      const packed = Array.isArray(poses);
      const samples = packed ? poses : recording ? recording.frames : live;
      const anchor = recording ? index : packed ? (index ?? poses.length - 1)
        : live.findLastIndex(sample => sample.t <= frame.t);
      const window = Array.isArray(samples) && Number.isInteger(anchor) && anchor < samples.length
        ? windowAt(samples, anchor, frame, half, packed ? 1 : fallbackHalf, packed) : [];
      return [
        group("activity", "球员活动密度", activity(window, field, ids, packed), "窗口内球员位置采样不足"),
        group("ball", "足球轨迹", ballTrail(window, frame), "窗口内没有可绘制的连续球位"),
        touchMap(window, frame, half, field, ids),
        sight,
      ];
    },
  };
}
