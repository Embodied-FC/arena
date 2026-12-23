const validHalf = half => half === 1 || half === 2;
const validEnd = end => end === "left" || end === "right";

export function replayOrientation(data, frame) {
  return {
    half: validHalf(frame?.half) ? frame.half : data.half === 2 ? 2 : 1,
    blue_defends: validEnd(frame?.blue_defends) ? frame.blue_defends : data.blue_defends,
  };
}

// Defending left means attacking toward positive X. Older recordings only have halves.
export function attackDirection({half, blue_defends}, side = 1) {
  const blue = validEnd(blue_defends) ? (blue_defends === "left" ? 1 : -1) : half === 2 ? -1 : 1;
  return side === 1 ? blue : -blue;
}

export function replayHeatInput(data, index) {
  const frame = data.frames[index], previous = data.frames[index - 1];
  const orientation = replayOrientation(data, frame), old = replayOrientation(data, previous);
  const continuous = previous && old.half === orientation.half &&
    attackDirection(old) === attackDirection(orientation);
  return {
    field: data.field, teams: data.teams, ...orientation,
    frame, previous: continuous ? previous : undefined,
    sigma: data.touchStudy?.transition_sigma_m,
  };
}

// Keep poses and the ball only; replay frames can also carry large motion blocks.
export function heatSnapshot({field: {type, length, width, goal_width}, teams, half, blue_defends, frame, previous, sigma}) {
  const sample = f => f && ({
    t: f.t, generation: f.generation, ball: f.ball ? [f.ball[0], f.ball[1]] : null,
    players: Object.fromEntries(Object.entries(f.players).map(([id, p]) => [id, {
      pose: [p.pose[0], p.pose[1], p.pose[2]], upright: p.upright, can_act: p.can_act,
    }])),
  });
  return {
    field: {type, length, width, goal_width}, teams: {...teams}, half, blue_defends, sigma,
    frame: sample(frame), previous: sample(previous),
  };
}

// Use velocity only from adjacent, actionable observations of the same play.
export function prepareField({field, teams, half, blue_defends, frame, previous, sigma}, side) {
  const full = field.type === "fifa_11v11", pace = full ? 2.35 : 1.55;
  const active = [], attackers = [], defenders = [];
  const dt = previous && previous.generation === frame.generation ? frame.t - previous.t : 0;
  for (const [id, player] of Object.entries(frame.players)) {
    if (!player.upright || !player.can_act) continue;
    let [x, y, yaw] = player.pose;
    const team = teams[id], old = previous?.players[id];
    active.push([team, x, y, yaw]);
    if (dt >= .04 && dt <= .16 && old?.can_act && old.upright) {
      const vx = (x - old.pose[0]) / dt, vy = (y - old.pose[1]) / dt;
      if (vx * vx + vy * vy <= 16) { x += .32 * vx; y += .32 * vy; }
    }
    (team === side ? attackers : defenders).push([id, x, y, yaw]);
  }
  const ball = frame.ball, [bx, by] = ball ?? [];
  const gap = id => Math.hypot(frame.players[id].pose[0] - bx, frame.players[id].pose[1] - by);
  const sender = ball && attackers.length
    ? attackers.reduce((a, b) => gap(a[0]) <= gap(b[0]) ? a : b)[0] : null;
  const receivers = attackers.filter(p => p[0] !== sender);
  const contact = ball ? defenders.reduce((d, p) => Math.min(d, gap(p[0])), Infinity) : Infinity;
  const goal = attackDirection({half, blue_defends}, side) * field.length / 2;
  return {
    ball, active, receivers, defenders, sender, contact, goal, pace,
    both: Boolean(attackers.length && defenders.length),
    goalHalfWidth: field.goal_width / 2, sigma: sigma || (full ? 9 : 4),
  };
}
