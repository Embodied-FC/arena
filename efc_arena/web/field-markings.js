const TAU = 2 * Math.PI;

// Coordinates in metres. Keep the live, spectator and replay paint in the
// same coordinate system as the server's field payload.
export function fieldMarkings(field) {
  const L = field.length / 2, W = field.width / 2;
  const lines = [
    [-L, -W, L, -W], [-L, W, L, W],
    [-L, -W, -L, W], [L, -W, L, W], [0, -W, 0, W],
  ];
  const arcs = [], spots = [];
  if (field.circle_radius > 0) arcs.push([0, 0, field.circle_radius, 0, TAU]);
  const dot = x => {
    const radius = field.penalty_mark_size / 2;
    if (radius > 0) spots.push([x, 0, radius]);
  };
  dot(0);

  const corner = field.corner_arc_radius;
  if (corner > 0) arcs.push(
    [L, W, corner, Math.PI, 1.5 * Math.PI],
    [L, -W, corner, .5 * Math.PI, Math.PI],
    [-L, W, corner, 1.5 * Math.PI, TAU],
    [-L, -W, corner, 0, .5 * Math.PI],
  );
  const markX = L - field.penalty_dist, radius = field.penalty_arc_radius;
  const cut = (field.penalty_area_length - field.penalty_dist) / radius;
  for (const side of [-1, 1]) {
    const goalX = side * L;
    for (const name of ["penalty_area", "goal_area"]) {
      const depth = field[`${name}_length`], width = field[`${name}_width`];
      if (!(depth > 0 && width > 0)) continue;
      const insideX = goalX - side * depth, y = width / 2;
      lines.push([goalX, -y, insideX, -y], [insideX, -y, insideX, y], [insideX, y, goalX, y]);
    }
    if (Number.isFinite(field.penalty_dist)) dot(side * markX);
    if (radius > 0 && cut < 1) {
      const span = Math.acos(Math.max(-1, cut)), axis = side > 0 ? Math.PI : 0;
      arcs.push([side * markX, 0, radius, axis - span, axis + span]);
    }
  }
  return { lines, arcs, spots };
}

export function cornerFlagPositions(field) {
  // Old replay archives have no corner_flags key.
  if (!(field.corner_flags ?? (field.type === "fifa_11v11"))) return [];
  const L = field.length / 2, W = field.width / 2;
  return [[-L, -W], [-L, W], [L, -W], [L, W]];
}

// Call with the canvas already transformed from field metres to its viewport.
export function paintFieldMarkings(ctx, field, { color, minLineWidth = 0 } = {}) {
  const { lines, arcs, spots } = fieldMarkings(field);
  ctx.strokeStyle = ctx.fillStyle = color;
  ctx.lineWidth = Math.max(minLineWidth, field.line_width || .05);
  ctx.lineCap = "round";
  ctx.beginPath();
  for (const [x1, y1, x2, y2] of lines) {
    ctx.moveTo(x1, y1);
    ctx.lineTo(x2, y2);
  }
  for (const [x, y, r, start, end] of arcs) {
    ctx.moveTo(x + r * Math.cos(start), y + r * Math.sin(start));
    ctx.arc(x, y, r, start, end);
  }
  ctx.stroke();
  ctx.beginPath();
  for (const [x, y, r] of spots) {
    ctx.moveTo(x + r, y);
    ctx.arc(x, y, r, 0, TAU);
  }
  ctx.fill();
}
