const positive = value => Number.isFinite(value) && value > 0;
export const validEnd = value => value === "left" || value === "right";
const dimensions = [
  "circle_radius", "penalty_dist", "penalty_area_length", "penalty_area_width",
  "goal_area_length", "goal_area_width", "goal_depth", "goal_height", "goal_post_radius",
  "border_strip_width", "corner_arc_radius", "line_width", "penalty_mark_size",
  "penalty_arc_radius", "outer_length", "outer_width",
];

export function metadata(input) {
  const { field, teams } = input || {};
  if (!positive(field?.length) || !positive(field.width) || !positive(field.goal_width) ||
      !teams || typeof teams !== "object" || Array.isArray(teams)) return null;
  const robotIds = Object.entries(teams);
  const sides = [...new Set(robotIds.map(([, team]) => team))].sort((a, b) => a - b);
  if (!sides.length || sides.length > 2 || !sides.every(Number.isSafeInteger)) return null;
  const normalized = sides.every(team => team === 1 || team === 2);
  return {
    field: {
      type: typeof field.type === "string" ? field.type : "custom",
      length: field.length, width: field.width, goal_width: field.goal_width,
      ...Object.fromEntries(dimensions.filter(key => Number.isFinite(field[key]) && field[key] >= 0)
        .map(key => [key, field[key]])),
    },
    teams: Object.fromEntries(robotIds.map(([robotId, team]) => [robotId, normalized ? team : sides.indexOf(team) + 1])),
    numbers: Object.fromEntries(robotIds.flatMap(([robotId]) => {
      const number = (input.player_numbers || input.numbers)?.[robotId];
      return Number.isSafeInteger(number) ? [[robotId, number]] : [];
    })),
    half: input.half === 2 ? 2 : 1,
    ...(validEnd(input.blue_defends) ? { blue_defends: input.blue_defends } : {}),
  };
}

export function xy(value) {
  return Array.isArray(value) && Number.isFinite(value[0]) && Number.isFinite(value[1])
    ? [value[0], value[1]] : null;
}

export function frameAtPose(meta, raw, t, generation, readPlayer) {
  if (!Number.isFinite(t) || !Number.isSafeInteger(generation) || !raw) return null;
  const players = Object.fromEntries(Object.keys(meta.teams).flatMap(robotId => {
    if (!Object.hasOwn(raw, robotId)) return [];
    const player = readPlayer(raw[robotId], robotId);
    return player?.pose.length === 3 && player.pose.every(Number.isFinite) ? [[robotId, player]] : [];
  }));
  return { t, generation, players };
}

export function withPrevious(snapshot, previous) {
  const current = snapshot.frame;
  const interval = previous && current.generation === previous.generation ? current.t - previous.t : 0;
  return interval >= .04 - 1e-8 && interval <= .16 + 1e-8 ? { ...snapshot, previous } : snapshot;
}
