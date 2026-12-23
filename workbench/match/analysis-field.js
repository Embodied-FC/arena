export {advantage} from "../tactics/control.js";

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

const skills = {
  walk: ["行走", "Walk"], chase: ["追球", "Chase"], shoot: ["出脚", "Shoot"],
  shoot_stream: ["连踢", "ShootStream"], dribble: ["带球", "Dribble"],
  get_up: ["起身", "GetUp"], hold: ["保持", "Hold"], raw_joint: ["关节", "RawJoint"],
};
const fixed = n => (Math.abs(n) < .005 ? 0 : n).toFixed(2);
const degrees = a => `${Math.round(Math.atan2(Math.sin(a), Math.cos(a)) * 180 / Math.PI)}°`;

// These are controller targets. Never derive them from the tactic, subsequent
// displacement or a nearby ball. Walk uses forward/left axes, kicks use field yaw.
export function gaitInfo(g, yaw) {
  const {skill, vx, vy, vtheta, heading_world: heading, speed, recovery} = g;
  const [label, code] = skills[skill] || [skill || "无记录", ""];
  let action = label, detail = "", vector = null;
  if (["walk", "chase"].includes(skill) && [vx, vy, vtheta].every(Number.isFinite)) {
    const magnitude = Math.hypot(vx, vy);
    if (magnitude > 0) {
      vector = {kind: "walk", heading: yaw + Math.atan2(vy, vx), length: .82 + Math.min(.58, .34 * magnitude)};
    } else if (vtheta) {
      action = vtheta > 0 ? "左转" : "右转";
      vector = {kind: vtheta > 0 ? "left" : "right", heading: yaw, length: .88};
    } else action = "停步";
    detail = `前 ${fixed(vx)} · 左 ${fixed(vy)} m/s · 转 ${fixed(vtheta)} rad/s`;
  } else if (["shoot", "shoot_stream", "dribble"].includes(skill) &&
             Number.isFinite(heading) && Number.isFinite(speed)) {
    const carry = skill === "dribble";
    if (!g.stop && speed > 0) {
      vector = {kind: carry ? "dribble" : "shoot", heading, length: carry ? 1.26 : 1.52};
      const foot = g.foot === 1 ? "左脚 · " : g.foot === 2 ? "右脚 · " : "";
      detail = `${foot}场上 ${degrees(heading)} · 目标球速 ${fixed(speed)} m/s`;
    } else {
      action = "停球";
      detail = "目标球速 0.00 m/s";
    }
  } else if (skill === "get_up") {
    if (g.result) action = g.result === "upright_verified" ? "已起身" : "起身失败";
    detail = g.prone == null ? "" : g.prone ? "俯卧起身" : "仰卧起身";
  }
  const state = [];
  if (g.down) state.push("倒地");
  if (recovery?.attempt) state.push(`起身 ${recovery.attempt}/${recovery.limit}`);
  const failure = recovery?.failure || (g.result !== "upright_verified" && g.result);
  if (failure) state.push(failure === "still_not_upright" ? "未能站起" :
    failure === "recovery_timeout" ? "起身超时" : failure);
  if (Number.isFinite(recovery?.retry_s)) state.push(`冷却 ${fixed(recovery.retry_s)} s`);
  else if (failure && recovery?.attempt >= recovery?.limit) state.push("次数用尽");
  return {action, code, vector, detail, state: state.join(" · "), down: Boolean(g.down),
    label: [action, code && `${code}${g.seq == null ? "" : ` #${g.seq}`}`].filter(Boolean).join(" · ")};
}

export function commandsFor(frame, seat, local, pose) {
  const commands = {};
  for (const [id, player] of Object.entries(frame.players)) {
    if (local && id !== seat) continue;
    const gait = pose?.gaits ? pose.gaits[id] : player.gait;
    let yaw = player.pose[2];
    const q = pose?.poses[id];
    if (q) {
      const [w,x,y,z] = q.subarray(3,7);
      yaw = Math.atan2(2*(w*z+x*y), 1-2*(y*y+z*z));
    }
    commands[id] = gaitInfo(gait ?? {skill: player.skill, down: !player.upright}, yaw);
  }
  return commands;
}

// A unit glyph points along +X. Reuse the same silhouettes on the 2D board
// and the instanced, depth-tested pitch markers.
export function gaitGlyph(ctx, kind) {
  const color = kind === "shoot" ? "#ffbc39" : kind === "dribble" ? "#39ffc2" : "#f5fcff";
  ctx.save();
  ctx.lineCap = ctx.lineJoin = "round";
  ctx.beginPath();
  if (kind === "left" || kind === "right") {
    if (kind === "right") ctx.scale(1,-1);
    ctx.arc(0, 0, .68, 1.25, -1.22, true);
    ctx.lineTo(.48, -.7); ctx.moveTo(.235, -.64); ctx.lineTo(.36, -.4);
  } else {
    ctx.moveTo(.14, 0);
    if (kind === "dribble") {
      ctx.lineTo(.415, 0);
      ctx.arc(.52, 0, .105, Math.PI, 3*Math.PI);
      ctx.moveTo(.625, 0);
    }
    ctx.lineTo(kind === "shoot" ? .73 : .9, 0);
    const head = x => {
      ctx.moveTo(x-.17, -.125); ctx.lineTo(x, 0); ctx.lineTo(x-.17, .125);
    };
    if (kind === "shoot") head(.73);
    head(.92);
  }
  ctx.lineWidth = .095; ctx.strokeStyle = "#06232cdb"; ctx.stroke();
  ctx.lineWidth = .052; ctx.strokeStyle = color; ctx.stroke();
  ctx.restore();
}

// Each packed float32 block ends at frame.t. Use the last physical pose at the
// cursor, never a future sample. Local visibility is only known at sensor ticks.
export function recordedMotion(scene, frames) {
  const { seats, dt } = scene, stride = seats.length * 38 + 7;
  const blocks = new WeakMap();
  function block(f) {
    if (!blocks.has(f)) {
      const bytes = bytes64(f.motion);
      if (!bytes.byteLength || bytes.byteLength % (stride * 4)) throw Error("缺少完整的 T2 姿态");
      blocks.set(f, new Float32Array(bytes.buffer, bytes.byteOffset, bytes.byteLength / 4));
    }
    return blocks.get(f);
  }
  return (index, cursor, seat, local) => {
    const f = frames[index], next = frames[index+1], p = f.players[seat];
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
    const poses = {}, gaits = {};
    const step = offset / stride;
    for (const id of seats) {
      if (!local || id === seat || p.visible.includes(id)) poses[id] = q.subarray(offset, offset + 38);
      if (!local || id === seat) {
        gaits[id] = f.players[id]?.gait;
        for (let i = 0; updates && i <= step; i++) {
          if (updates[i] && Object.hasOwn(updates[i], id)) gaits[id] = updates[i][id];
        }
      }
      offset += 38;
    }
    const ball = local && !p.sees_ball ? null : q.subarray(offset, offset + 7);
    return {sim_time: time, generation: f.generation, poses, ball, gaits};
  };
}

export function attackEvents(frames, seats) {
  const events = [];
  for (const [i, f] of frames.entries()) {
    const prev = frames[i-1];
    for (const seat of seats) {
      const p = f.players[seat], plan = p.decision, kind = plan?.intent;
      if (!["pass", "shoot", "carry", "clear", "through"].includes(kind)) continue;
      const before = prev?.players[seat];
      if (prev?.generation === f.generation && before.pilot === p.pilot && before.decision?.intent === kind) {
        // Dribble streams renew at every decision. Each kick is a separate task.
        if (kind === "carry" || before.decision.t === plan.t) continue;
        if (plan.seq != null ? before.decision.seq === plan.seq :
            plan.candidates.some(c => c.reason === "shooting")) continue;
      }
      events.push({i, seat, kind});
    }
  }
  return events;
}

// A continuous marking run is one event. Only use the selected player's
// recorded reasoning; an unseen opponent's actual pose is not evidence.
export function oppositionEvents(frames, seats) {
  const events = [], active = new Map();
  for (const [i, frame] of frames.entries()) {
    for (const seat of seats) {
      const player = frame.players[seat], choices = player.decision?.candidates ?? [];
      // One menu entry per seat and frame. Prefer the action actually taken,
      // then the less frequent through-ball risk over a rejected short pass.
      const risk = kind => choices.find(c => !c.chosen && c.threat && c.kind === kind
        && ["intercept","blocked"].includes(c.reason));
      const c = choices.find(c => c.chosen && (["cut_lane","mark","unmark","recycle","shield"].includes(c.reason)
        || (c.threat && ["motor_trap","motor_shield"].includes(c.reason))))
        ?? risk("through") ?? risk("pass");
      if (!c) { active.delete(seat); continue; }
      const key = `${frame.generation}:${player.pilot}:${c.kind}:${c.reason}:${c.threat}`;
      if (active.get(seat) === key) continue;
      active.set(seat, key);
      events.push({i, seat, kind:c.reason, action:c.kind, threat:c.threat});
    }
  }
  return events;
}

// One event per issued maneuver, not per continuation or repeated decision sample.
export function paceEvents(frames, seats) {
  const events = [];
  for (const [i, frame] of frames.entries()) {
    const prev = frames[i-1];
    for (const seat of seats) {
      const player = frame.players[seat], plan = player.decision;
      const pace = plan?.candidates?.find(c => c.chosen && c.pace?.applied)?.pace;
      if (pace?.phase !== "start") continue;
      const before = prev?.players[seat];
      if (prev?.generation === frame.generation && before?.pilot === player.pilot &&
          before?.decision?.t === plan.t && before?.decision?.seq === plan.seq) continue;
      events.push({i, seat, kind:pace.reason, threat:pace.threat, issued:plan.t});
    }
  }
  return events;
}

// Start on sustained play rather than a brief dribble attempt at kickoff.
export function replayFocus(frames, events) {
  let focus = events[0], longest = -1;
  for (const event of events) {
    if (event.kind !== "carry") continue;
    const {i, seat} = event, start = frames[i];
    let end = i;
    while (end + 1 < frames.length) {
      const next = frames[end + 1], player = next.players[seat];
      if (next.generation !== start.generation || player.pilot !== start.players[seat].pilot ||
          player.decision?.intent !== "carry") break;
      end++;
    }
    if (end - i > longest) { focus = event; longest = end - i; }
  }
  return focus;
}

export function compareForecast(frames, index, seat) {
  const frame = frames[index], plan = frame.players[seat]?.decision;
  if (!plan?.forecast) return null;
  const t = plan.t + .4;
  const i = frameAt(frames, t);
  const a = frames[i], b = t - a.t < 1e-6 ? a : frames[i + 1];
  // Never compare against a placement, or interpolate across a recording gap.
  if (!b || a.generation !== frame.generation || b.generation !== frame.generation ||
      b.t - a.t > .16 || !a.ball || !b.ball) return null;
  const ratio = a === b ? 0 : (t - a.t) / (b.t - a.t);
  const xy = a.ball.map((v, j) => v + ratio * (b.ball[j] - v));
  return { xy, error: Math.hypot(xy[0] - plan.forecast[0], xy[1] - plan.forecast[1]) };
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

export function tacticalBoard(canvas, select, repaint, pin) {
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

  return function draw(data, frame, seat, layers, result, commands) {
    const {ctx, w, h} = fitCanvas(canvas);
    if (!w || !h) return;
    const f = data.field, L = f.length / 2, W = f.width / 2;
    const unit = Math.min(w / (f.length + 2*f.goal_depth + 1.3), h / (f.width + 1.4));
    const X = x => w / 2 + x * unit, Y = y => h / 2 - y * unit;
    const point = p => [X(p[0]), Y(p[1])];
    const radius = Math.max(8, Math.min(17, .36 * unit));
    const player = frame.players[seat], plan = player.decision;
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
    const heat = !layers.local && layers.surface;
    unproject = heat ? (x,y) => [(x-w/2)/unit, (h/2-y)/unit] : null;
    if (heat) ctx.drawImage(heat.canvas, X(-L), Y(W), 2*L*unit, 2*W*unit);
    const markings = "#ebfae2af";
    ctx.lineWidth = Math.max(1, unit * f.line_width);
    ctx.strokeStyle = markings;
    ctx.strokeRect(X(-L), Y(W), 2*L*unit, 2*W*unit);
    for (const s of [-1,1]) {
      ctx.strokeStyle = markings;
      for (const [depth,width] of [[f.penalty_area_length, f.penalty_area_width], [f.goal_area_length, f.goal_area_width]]) {
        ctx.strokeRect(X(s*L), Y(width/2), -s*depth*unit, width*unit);
      }
      if (f.penalty_arc_radius) {
        const a = Math.acos((f.penalty_area_length-f.penalty_dist)/f.penalty_arc_radius);
        ctx.save(); ctx.translate(X(s*L), Y(0)); ctx.scale(s, 1); ctx.beginPath();
        ctx.arc(-f.penalty_dist*unit, 0, f.penalty_arc_radius*unit, Math.PI-a, Math.PI+a);
        ctx.stroke();
        for (const side of [-1, 1]) {
          ctx.beginPath();
          ctx.arc(0, side*W*unit, f.corner_arc_radius*unit, Math.PI, Math.PI+side*Math.PI/2, side<0);
          ctx.stroke();
        }
        ctx.restore();
      }
      ctx.fillStyle = s < 0 ? "#489aff55" : "#ff647255";
      ctx.fillRect(X(s*L), Y(f.goal_width/2), s*f.goal_depth*unit, f.goal_width*unit);
      ctx.strokeStyle = "#ffffffde";
      ctx.strokeRect(X(s*L), Y(f.goal_width/2), s*f.goal_depth*unit, f.goal_width*unit);
      ring([s * (L-f.penalty_dist), 0], 1.5, markings, markings);
    }
    line([0,-W], [0,W], markings);
    ring([0,0], f.circle_radius*unit, markings);
    if (layers.sight && player.vision.length) {
      ctx.beginPath();
      for (const p of player.vision) ctx.lineTo(...point(p));
      ctx.closePath(); ctx.fillStyle = "#5df2df24"; ctx.fill();
      ctx.strokeStyle = cone; ctx.lineWidth = 1.3; ctx.setLineDash([5,4]); ctx.stroke(); ctx.setLineDash([]);
    }
    if (layers.routes && plan) {
      for (const c of plan.candidates) {
        if (c.kind !== "pass" || !c.target || c.chosen || !plan.estimate) continue;
        line(plan.estimate, c.target, "#f7fcff99", 1.5, [5,6]);
        ring(c.target, 3, "#ffffffbb");
      }
      if (plan.target) {
        const from = ["shoot","clear","carry","pass","through"].includes(plan.intent) ? plan.estimate : player.pose;
        if (from) line(from, plan.target, selected, 2.6);
        ring(plan.target, 6, selected, "#1a3c2d", 2);
        ring(plan.target, 1.5, selected, selected);
      }
    }
    hits = [];
    const order = Object.keys(frame.players).filter(id => id !== seat).concat(seat);
    if (layers.gait) for (const id of order) {
      const vector = commands[id]?.vector;
      if (!vector) continue;
      const length = Math.max(radius + 12, unit * vector.length);
      ctx.save();
      ctx.translate(...point(frame.players[id].pose));
      ctx.rotate(-vector.heading);
      ctx.scale(length, length);
      gaitGlyph(ctx, vector.kind);
      ctx.restore();
    }
    for (const id of order) {
      const p = frame.players[id], own = id === seat, visible = player.visible.includes(id);
      if (layers.local && !visible && !own) continue;
      const [x, y] = point(p.pose);
      const color = data.teams[id] === 1 ? "#1163ce" : "#d32846";
      hits.push({ id, x, y, r: Math.max(15, radius+5) });
      if (own || (visible && layers.sight)) ring(p.pose, radius + 4, own ? selected : cone, null, own ? 3 : 1.6);
      if (!layers.gait || !commands[id]?.vector) {
        ctx.save(); ctx.translate(x,y); ctx.rotate(-p.pose[2]);
        ctx.fillStyle = own ? selected : "#fff";
        ctx.beginPath(); ctx.moveTo(radius + 7,0); ctx.lineTo(radius,-4); ctx.lineTo(radius,4); ctx.fill();
        ctx.restore();
      }
      const showState = !layers.local || own;
      ring(p.pose, radius, "#f2f8ff", showState && !p.can_act ? "#586269" : color);
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.font = `bold ${Math.max(10, radius)}px "Avenir Next",sans-serif`;
      ctx.fillStyle = "#fff"; ctx.fillText(data.numbers[id], x, y + .5);
      if (showState && !p.upright) line([p.pose[0]-.25,p.pose[1]-.25], [p.pose[0]+.25,p.pose[1]+.25], amber, 2);
    }
    if (layers.sight && plan?.memory && !player.sees_ball) {
      ctx.setLineDash([3,3]); ring(plan.memory, 8, amber, "#442e0aaa", 2); ctx.setLineDash([]);
      if (plan.estimate) line(plan.memory, plan.estimate, amber, 1.5, [3,2]);
    }
    if (layers.forecast && plan?.forecast) {
      const [x,y] = point(plan.forecast);
      ctx.save(); ctx.translate(x,y); ctx.rotate(Math.PI/4);
      ctx.strokeStyle = amber; ctx.lineWidth = 2; ctx.strokeRect(-5,-5,10,10); ctx.restore();
      if (result && !layers.local) {
        line(plan.forecast, result.xy, amber, 2, [3,3]);
        ring(result.xy, 4, "white", "#10232b");
      }
    }
    if (frame.ball && (!layers.local || player.sees_ball)) {
      const r = Math.max(4, unit * .14);
      ring(frame.ball, r, "#0a151e", "#fff", 2);
      if (player.sees_ball && layers.sight) ring(frame.ball, r + 3, cone);
    }
    if (heat?.marker) {
      ring(heat.marker, 7, "#061a23", null, 4);
      ring(heat.marker, 7, "#fff8b0", null, 2);
      ring(heat.marker, 1, "#fff", "#fff");
    }
  };
}
