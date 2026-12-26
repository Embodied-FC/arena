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

function fieldDimensions({type, length, width, goal_width}) {
  return {type, length, width, goal_width};
}

// Keep poses and the ball only; replay frames can also carry large motion blocks.
export function matchSnapshot({field, teams, half, blue_defends, frame, previous}) {
  const sample = f => f && ({
    t: f.t, generation: f.generation, ball: f.ball ? [f.ball[0], f.ball[1]] : null,
    players: Object.fromEntries(Object.entries(f.players).map(([id, p]) => [id, {
      pose: [p.pose[0], p.pose[1], p.pose[2]], upright: p.upright, can_act: p.can_act,
    }])),
  });
  return {
    field: fieldDimensions(field), teams: {...teams}, half, blue_defends: blue_defends ?? null,
    frame: sample(frame), previous: sample(previous) ?? null,
  };
}

// The host supplies an authorized seat sample. Never derive its contents from
// the match's global poses or send the other seat channel to the model.
export function seatSnapshot({field, frame}, seat, channel) {
  if (!field || !seat) return null;
  const {robot_id, team, t, generation} = seat, sample = seat[channel];
  if (typeof robot_id !== "string" || !robot_id || (team !== 1 && team !== 2) || !Number.isFinite(t) ||
      !Number.isSafeInteger(generation) || generation < 0 || generation !== frame?.generation ||
      !sample || typeof sample !== "object" || Array.isArray(sample)) return null;
  if (channel === "observation" &&
      ((Object.hasOwn(sample, "robot_id") && sample.robot_id !== robot_id) ||
       (Object.hasOwn(sample, "generation") && sample.generation !== generation))) return null;
  if (typeof field.type !== "string" || ![field.length, field.width, field.goal_width].every(Number.isFinite)) return null;
  return {field: fieldDimensions(field), robot_id, team, t, generation, [channel]: sample};
}
