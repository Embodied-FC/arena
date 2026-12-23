export const sigmoid = x => 1 / (1 + Math.exp(-x));
export const flight = (v, d) => .65 + (v - Math.sqrt(v * v - .6 * d)) / .3;

// The pass-speed calibration covers the first three seconds of rolling.
export const passSpeed = d => d < 2.5 || d > 13.66 ? 0 : Math.min(13.66, Math.max(4.49, d + .9)) / 3 + .45;

export function first(players, x, y, pace) {
  let best = Infinity;
  for (const [, px, py, yaw] of players) {
    const dx = x - px, dy = y - py;
    const turn = Math.abs(Math.atan2(dy, dx) - yaw) % (2 * Math.PI);
    const eta = Math.sqrt(dx * dx + dy * dy) / pace + Math.min(.55, .21 * Math.min(turn, 2 * Math.PI - turn));
    best = Math.min(best, eta);
  }
  return best;
}
