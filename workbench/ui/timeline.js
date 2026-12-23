// Never interpolate across a restart, a long stall or a ball placement.
export function samplePose(previous, next, amount) {
  const poses = {};
  const blend = previous && next.generation === previous.generation &&
    next.sim_time >= previous.sim_time && next.sim_time - previous.sim_time < .16 && amount < 1;
  function pose(a, b) {
    if (!blend || !a || !b || Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]) > 1) return b;
    // WXYZ quaternions q and -q describe the same rotation.
    const sign = a[3]*b[3] + a[4]*b[4] + a[5]*b[5] + a[6]*b[6] < 0 ? -1 : 1;
    const result = b.map((x, i) => a[i] * (1 - amount) + x * amount * (i >= 3 && i <= 6 ? sign : 1));
    const length = Math.hypot(result[3], result[4], result[5], result[6]);
    for (let i = 3; i <= 6; i++) result[i] /= length;
    return result;
  }
  for (const [seat, q] of Object.entries(next.poses)) poses[seat] = pose(previous?.poses[seat], q);
  return { ...next, poses, ball: pose(previous?.ball, next.ball) };
}

export function atTime(frames, time) {
  const end = frames.findIndex(frame => frame.sim_time >= time);
  if (end <= 0) return end === 0 ? frames[0] : frames.at(-1);
  const a = frames[end - 1], b = frames[end];
  if (time === b.sim_time) return b;
  const amount = (time - a.sim_time) / (b.sim_time - a.sim_time);
  const sample = samplePose(a, b, amount);
  if (a.score) sample.score = a.score;
  if (a.clock != null) sample.clock = a.clock + (b.clock - a.clock) * amount;
  return sample;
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

export async function readPoses(token, signal, receive, url = token ? "/api/game/player" : "/api/game/watch") {
  const headers = token ? { Authorization: `Bearer ${token}` } : {};
  const response = await fetch(url, { signal, headers });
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

// Project one articulated link along rays from the player's lens, never the
// broadcast camera. A link crossing the horizon casts out to the pitch edge.
export function linkShadow(eye, corners, reach) {
  if (!(eye.z > .01) || !corners.some(p => p.z < eye.z)) return [];
  const below = corners.filter(p => p.z < eye.z);
  if (below.length !== corners.length) {
    // Each bit in the corner index selects one box axis. Clip the 12
    // edges in 3D before projecting; an above-lens vertex is not a ray
    // to the pitch, even if its XY happens to be inside the footprint.
    corners.forEach((a, i) => {
      if (a.z >= eye.z) return;
      for (const bit of [1, 2, 4]) {
        const b = corners[i ^ bit];
        if (b.z < eye.z) continue;
        const t = (eye.z - a.z) / (b.z - a.z);
        below.push({ x: a.x + t*(b.x-a.x), y: a.y + t*(b.y-a.y), z: eye.z });
      }
    });
  }
  const points = below.map(p => {
    const dx = p.x - eye.x, dy = p.y - eye.y;
    const scale = Math.min(eye.z / Math.max(.00001, eye.z - Math.max(0, p.z)),
      reach / Math.max(.00001, Math.hypot(dx, dy)));
    return [eye.x + dx * scale, eye.y + dy * scale];
  }).sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  // Convex hull per link, not per player: keep gaps between the legs open.
  function side(sequence) {
    const edge = [];
    for (const p of sequence) {
      while (edge.length >= 2) {
        const a = edge.at(-2), b = edge.at(-1);
        if ((b[0]-a[0]) * (p[1]-a[1]) > (b[1]-a[1]) * (p[0]-a[0])) break;
        edge.pop();
      }
      edge.push(p);
    }
    edge.pop();
    return edge;
  }
  return side(points).concat(side(points.reverse()));
}
