import { paintFieldMarkings } from "../field-markings.js";
import { attackDirection } from "../layers/field.js";

export function frameAt(frames, t) {
  let lo = 0, hi = frames.length;
  while (lo + 1 < hi) {
    const mid = (lo + hi) >> 1;
    if (frames[mid].t <= t + 1e-6) lo = mid;
    else hi = mid;
  }
  return lo;
}

export function bytes64(text) {
  return Uint8Array.fromBase64 ? Uint8Array.fromBase64(text) : Uint8Array.from(atob(text), c => c.charCodeAt(0));
}

const isRecord = value => value !== null && typeof value === "object" && !Array.isArray(value);
const point = value => Array.isArray(value) && Number.isFinite(value[0]) && Number.isFinite(value[1]);

export function validateRecording(recording) {
  const {teams, numbers, field, frames, scene} = recording ?? {};
  if (recording?.version !== 1 || !Array.isArray(frames) || !isRecord(teams) || !isRecord(numbers) ||
      !Number.isFinite(field?.length) || field.length <= 0 ||
      !Number.isFinite(field?.width) || field.width <= 0) throw Error("不是可用的比赛录像");
  if (!frames.length) throw Error("还没有开球样本，开球后可更新快照");
  const robotIds = Object.keys(teams);
  if (!robotIds.length || !robotIds.every(id => [1, 2].includes(teams[id]) &&
      Object.hasOwn(numbers, id) && Number.isFinite(numbers[id]))) throw Error("录像缺少有效的球员名单");
  function validPlayer(player) {
    return point(player?.pose) && Number.isFinite(player.pose[2]) &&
      (player.visible == null || Array.isArray(player.visible) && player.visible.every(id => Object.hasOwn(teams, id))) &&
      (player.vision == null || Array.isArray(player.vision) && player.vision.every(point));
  }
  if (!frames.every((frame, i) => isRecord(frame?.players) && Number.isFinite(frame.t) &&
      Number.isInteger(frame.generation) && (!i || frame.t > frames[i-1].t) && point(frame.score) &&
      (frame.ball == null || point(frame.ball)) &&
      Object.keys(frame.players).length === robotIds.length &&
      robotIds.every(id => Object.hasOwn(frame.players, id) && validPlayer(frame.players[id])))) {
    throw Error("录像缺少有效的球员、比分或时间信息");
  }
  // Version 1 archives written before the identity change still contain this scene order.
  return scene?.seats && !scene.robot_ids ? {...recording, scene: {...scene, robot_ids: scene.seats}} : recording;
}

export function visibleRobots(player) {
  return player.visible ?? [];
}

export const hasGeometricObservation = player => Array.isArray(player.observation?.objects);

export function hasSight(player) {
  return Boolean(hasGeometricObservation(player) || player.vision?.length ||
    player.visible?.length || typeof player.sees_ball === "boolean");
}

const xyz = value => point(value) && Number.isFinite(value[2]);

export function observedObjects(player, team, frame) {
  const source = player.observation;
  if (!xyz(source?.self_pose) || !Array.isArray(source.objects) || ![1, 2].includes(team) ||
      source.generation !== frame.generation || !Number.isFinite(source.sim_time) ||
      (Number.isFinite(frame.sim_time_s) && source.sim_time > frame.sim_time_s + 1e-6)) return null;
  // Use the direction at exposure, not the current replay half. Legacy
  // observations always used the first-half orientation.
  const [x, y, yaw] = source.self_pose, side = attackDirection(source, team);
  const c = Math.cos(yaw), s = Math.sin(yaw);
  let ball = null;
  const robots = [];
  for (const object of source.objects) {
    if (!xyz(object?.position_robot) || !["Ball", "Person", "Opponent"].includes(object.label)) continue;
    const [forward, left, height] = object.position_robot;
    const at = [side * (x + c * forward - s * left), side * (y + s * forward + c * left), height];
    if (!at.every(Number.isFinite)) continue;
    if (object.label === "Ball") ball ??= at;
    else robots.push({point: at, opponent: object.label === "Opponent"});
  }
  const selfPose = [side * x, side * y, Math.atan2(side * s, side * c)];
  return {sampleTime: source.sim_time, selfPose, robots, ball};
}

export function ballDistance(player, ball) {
  return point(player?.pose) && point(ball) ? Math.hypot(player.pose[0] - ball[0], player.pose[1] - ball[1]) : null;
}

export function matchEvents(frames) {
  const events = [];
  for (let i = 1; i < frames.length; i++) {
    const before = frames[i-1], after = frames[i];
    const score = before.score[0] !== after.score[0] || before.score[1] !== after.score[1];
    const half = [1, 2].includes(before.half) && [1, 2].includes(after.half) && before.half !== after.half;
    const generation = before.generation !== after.generation;
    if (score || half || generation) events.push({i, score, half, generation});
  }
  return events;
}

function poseYaw(q) {
  const [w, x, y, z] = q.subarray(3, 7);
  return Math.atan2(2*(w*z + x*y), 1 - 2*(y*y + z*z));
}

const exposures = new WeakMap();
export function exposurePose(scene, robotId, player) {
  if (!scene || !player.exposure) return null;
  if (!exposures.has(player)) {
    // A standard exposure packs the observer, ordered visible seats, then
    // the ball if detected. No hidden pose is included.
    const poses = Object.create(null);
    let ball = null;
    try {
      const bytes = bytes64(player.exposure.motion);
      if (bytes.byteLength % 4) throw Error("无效的相机曝光数据");
      const q = new Float32Array(bytes.buffer, bytes.byteOffset, bytes.byteLength / 4);
      let offset = 0;
      for (const id of [robotId, ...visibleRobots(player)]) {
        const width = scene.pose_widths ? scene.pose_widths[id] : 38;
        if (!Number.isSafeInteger(width) || width < 7 || offset + width > q.length) {
          throw Error("无效的曝光姿态尺寸");
        }
        poses[id] = q.subarray(offset, offset + width);
        offset += width;
      }
      if (q.length !== offset + (player.sees_ball ? 7 : 0) || !q.every(Number.isFinite)) {
        throw Error("缺少完整的曝光姿态");
      }
      if (player.sees_ball) ball = q.subarray(offset);
    } catch {
      // A corrupt exposure cannot be replaced with the later global pose.
      exposures.set(player, {poses: Object.create(null), ball: null});
      return exposures.get(player);
    }
    exposures.set(player, {poses, ball});
  }
  return exposures.get(player);
}

// Each packed float32 block ends at frame.t. Use the last physical pose at the
// cursor; the local scene uses the exposure associated with the control frame.
export function recordedMotion(scene, frames) {
  const { robot_ids: robotIds, dt, pose_widths } = scene;
  const widths = robotIds.map(id => pose_widths ? pose_widths[id] : 38);
  if (!widths.every(width => Number.isSafeInteger(width) && width >= 7)) throw Error("无效的机器人姿态尺寸");
  const stride = widths.reduce((sum, width) => sum + width, 7);
  const blocks = new WeakMap();
  function block(f) {
    if (!blocks.has(f)) {
      const bytes = bytes64(f.motion);
      if (!bytes.byteLength || bytes.byteLength % (stride * 4)) throw Error("缺少完整的机器人姿态");
      blocks.set(f, new Float32Array(bytes.buffer, bytes.byteOffset, bytes.byteLength / 4));
    }
    return blocks.get(f);
  }
  function observerAt(index, robotId, {sampleTime, selfPose}) {
    const generation = frames[index].generation;
    const seat = robotIds.indexOf(robotId), width = widths[seat];
    const seatOffset = widths.slice(0, seat).reduce((n, size) => n + size, 0);
    for (let i = index; i >= 0 && frames[i].generation === generation; i--) {
      const sample = frames[i], t = sample.sim_time_s ?? sample.t;
      if (t < sampleTime - 1e-6) break;
      const prev = frames[i-1];
      if (prev?.generation === generation && (prev.sim_time_s ?? prev.t) >= sampleTime - 1e-6) continue;
      const ahead = Math.round((t - sampleTime) / dt);
      if (Math.abs(t - ahead * dt - sampleTime) > 1e-6) break;
      const values = block(sample), poseOffset = values.length - stride * (ahead + 1);
      if (poseOffset < 0 || ahead < 0) break;
      const offset = poseOffset + seatOffset, q = values.slice(offset, offset + width);
      // The captured articulation is useful, but ground location and heading
      // come from the sensor's self pose. Keep the tilt at that same tick.
      q[0] = selfPose[0]; q[1] = selfPose[1];
      const angle = (selfPose[2] - poseYaw(q)) / 2;
      const c = Math.cos(angle), s = Math.sin(angle);
      const [w, x, y, z] = q.subarray(3, 7);
      q.set([c * w - s * z, c * x - s * y, c * y + s * x, c * z + s * w], 3);
      return q;
    }
    return null;
  }
  return (index, cursor, robotId, local, observation, knownGeometry) => {
    const f = frames[index], next = frames[index+1], p = f.players[robotId];
    const geometry = knownGeometry || hasGeometricObservation(p);
    if (local && geometry) {
      const poses = Object.create(null);
      const own = observation && observerAt(index, robotId, observation);
      if (own) poses[robotId] = own;
      // A geometric detection supplies position, but no ball rotation or actor identity.
      const ball = observation?.ball ? [...observation.ball, 1, 0, 0, 0] : null;
      return {sim_time: f.t, generation: f.generation, poses, ball, gaits: {}};
    }
    const exposure = local && exposurePose(scene, robotId, p);
    if (exposure) {
      return {sim_time: f.t, generation: f.generation, ...exposure, gaits: {[robotId]: p.gait}};
    }
    let q = block(f), offset = q.length - stride, time = f.t, updates;
    if (!local && next && f.generation === next.generation && cursor > f.t) {
      const ahead = Math.ceil((next.t - cursor - 1e-6) / dt);
      const chunk = block(next), from = chunk.length - stride * (ahead + 1);
      if (from >= 0 && ahead >= 0) {
        q = chunk;
        offset = from;
        time = next.t - ahead * dt;
        updates = next.gait_updates;
      }
    }
    const poses = Object.create(null), gaits = Object.create(null);
    const step = offset / stride;
    for (const [i, id] of robotIds.entries()) {
      if (!local || id === robotId || visibleRobots(p).includes(id)) poses[id] = q.subarray(offset, offset + widths[i]);
      if (!local || id === robotId) {
        gaits[id] = f.players[id]?.gait;
        for (let i = 0; updates && i <= step; i++) {
          if (updates[i] && Object.hasOwn(updates[i], id)) gaits[id] = updates[i][id];
        }
      }
      offset += widths[i];
    }
    const ball = local && !p.sees_ball ? null : q.subarray(offset, offset + 7);
    return {sim_time: time, generation: f.generation, poses, ball, gaits};
  };
}

export function fitCanvas(canvas) {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  const ratio = Math.min(devicePixelRatio, 2);
  if (canvas.width !== Math.round(w * ratio) || canvas.height !== Math.round(h * ratio)) {
    canvas.width = Math.round(w * ratio);
    canvas.height = Math.round(h * ratio);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  ctx.clearRect(0, 0, w, h);
  return {ctx, w, h};
}

export function replayBoard(canvas, select, repaint, pin) {
  const turf = new Image();
  turf.onload = repaint;
  turf.src = document.querySelector("#turf").src;
  let hits = [], unproject;

  function hit(e) {
    const box = canvas.getBoundingClientRect();
    let best, distance = Infinity;
    for (const item of hits) {
      const d = Math.hypot(item.x - e.clientX + box.left, item.y - e.clientY + box.top);
      if (d < item.r && d < distance) { best = item.id; distance = d; }
    }
    return best;
  }
  canvas.onpointermove = e => { canvas.style.cursor = hit(e) ? "pointer" : unproject ? "crosshair" : ""; };
  canvas.onclick = e => {
    const id = hit(e);
    if (id) select(id);
    else if (unproject) pin(unproject(e.offsetX, e.offsetY));
  };

  return function draw(data, frame, robotId, layers) {
    const {ctx, w, h} = fitCanvas(canvas);
    if (!w || !h) return;
    const f = data.field, L = f.length / 2, W = f.width / 2;
    const unit = Math.min(w / (f.length + 2*f.goal_depth + 1.3), h / (f.width + 1.4));
    const X = x => w / 2 + x * unit, Y = y => h / 2 - y * unit;
    const point = p => [X(p[0]), Y(p[1])];
    const radius = Math.max(8, Math.min(17, .36 * unit));
    const player = frame.players[robotId];
    const observation = layers.observation;
    const geometry = layers.geometricSeat;
    const visibleIds = geometry ? [] : visibleRobots(player);
    const exposure = !geometry && exposurePose(data.scene, robotId, player);
    const fieldPose = id => {
      if (layers.local && geometry) return id === robotId ? observation?.selfPose : null;
      const q = layers.local && exposure?.poses[id];
      return q ? [q[0], q[1], poseYaw(q)] : frame.players[id].pose;
    };
    const selected = "#d5fb71", cone = "#89fff0", amber = "#ffcf60";
    const line = (a, b, color, size = 1.5, dash = []) => {
      ctx.beginPath(); ctx.moveTo(...point(a)); ctx.lineTo(...point(b));
      ctx.strokeStyle = color; ctx.lineWidth = size; ctx.setLineDash(dash); ctx.stroke(); ctx.setLineDash([]);
    };
    function ring(p, r, color, fill, stroke = 1.5) {
      ctx.beginPath(); ctx.arc(...point(p), r, 0, Math.PI * 2);
      if (fill) { ctx.fillStyle = fill; ctx.fill(); }
      ctx.strokeStyle = color; ctx.lineWidth = stroke; ctx.stroke();
    }
    ctx.fillStyle = "#164537";
    ctx.fillRect(X(-L), Y(W), 2*L*unit, 2*W*unit);
    if (turf.naturalWidth) {
      ctx.globalAlpha = .42;
      ctx.fillStyle = ctx.createPattern(turf, "repeat");
      ctx.fillRect(X(-L), Y(W), 2*L*unit, 2*W*unit);
      ctx.globalAlpha = 1;
    }
    for (let i = 0; i < 14; i += 2) {
      ctx.fillStyle = "#c9f9cf0c";
      ctx.fillRect(X(-L + i*L/7), Y(W), L*unit/7, 2*W*unit);
    }
    const surface = layers.surface;
    unproject = layers.canPin ? (x,y) => [(x-w/2)/unit, (h/2-y)/unit] : null;
    if (surface) ctx.drawImage(surface.canvas, X(-L), Y(W), 2*L*unit, 2*W*unit);
    const markings = "#ebfae2af";
    ctx.save();
    ctx.translate(X(0), Y(0));
    ctx.scale(unit, -unit);
    paintFieldMarkings(ctx, f, { color: markings, minLineWidth: 1 / unit });
    ctx.restore();
    ctx.lineWidth = Math.max(1, unit * f.line_width);
    for (const s of [-1,1]) {
      ctx.fillStyle = s === -layers.attackDirection ? "#489aff55" : "#ff647255";
      ctx.fillRect(X(s*L), Y(f.goal_width/2), s*f.goal_depth*unit, f.goal_width*unit);
      ctx.strokeStyle = "#ffffffde";
      ctx.strokeRect(X(s*L), Y(f.goal_width/2), s*f.goal_depth*unit, f.goal_width*unit);
    }
    hits = [];
    const order = Object.keys(data.teams).filter(id => id !== robotId).concat(robotId);
    for (const id of order) {
      const p = frame.players[id], own = id === robotId, visible = visibleIds.includes(id);
      if (layers.local && !geometry && (exposure ? !Object.hasOwn(exposure.poses, id) : !visible && !own)) continue;
      const position = fieldPose(id);
      if (!position) continue;
      const [x, y] = point(position);
      const color = data.teams[id] === 1 ? "#1163ce" : "#d32846";
      hits.push({ id, x, y, r: Math.max(15, radius+5) });
      if (own) ring(position, radius + 4, selected, null, 3);
      else if (visible && (!exposure || exposure.poses[id])) ring(exposure?.poses[id] ?? position, radius + 4, cone, null, 1.6);
      ctx.save(); ctx.translate(x,y); ctx.rotate(-position[2]);
      ctx.fillStyle = own ? selected : "#fff";
      ctx.beginPath(); ctx.moveTo(radius + 7,0); ctx.lineTo(radius,-4); ctx.lineTo(radius,4); ctx.fill();
      ctx.restore();
      const showState = !layers.local || own;
      ring(position, radius, "#f2f8ff", showState && p.can_act === false ? "#586269" : color);
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.font = `bold ${Math.max(10, radius)}px "Avenir Next",sans-serif`;
      ctx.fillStyle = "#fff"; ctx.fillText(data.numbers[id], x, y + .5);
      if (showState && p.upright === false) line([position[0]-.25,position[1]-.25], [position[0]+.25,position[1]+.25], amber, 2);
    }
    for (const detection of observation?.robots ?? []) ring(detection.point, radius + 4, cone, null, 1.6);
    const sightBall = geometry ? observation?.ball : exposure ? exposure.ball : player.sees_ball ? frame.ball : null;
    const ball = layers.local ? sightBall : frame.ball;
    const ballRadius = Math.max(4, unit * .14);
    if (ball) ring(ball, ballRadius, "#0a151e", "#fff", 2);
    if (sightBall) ring(sightBall, ballRadius + 3, cone);
    if (!layers.local && surface?.marker) {
      ring(surface.marker, 7, "#061a23", null, 4);
      ring(surface.marker, 7, "#fff8b0", null, 2);
      ring(surface.marker, 1, "#fff", "#fff");
    }
  };
}
