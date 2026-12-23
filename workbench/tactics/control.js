// Signed arrival-time advantage in seconds; positive means blue is first.
export function advantage(players, x, y, pace = 1.55) {
  let blue = Infinity, red = Infinity;
  for (const [team, px, py, yaw] of players) {
    const dx = x - px, dy = y - py;
    const turn = Math.abs(Math.atan2(dy, dx) - yaw) % (2 * Math.PI);
    const eta = Math.sqrt(dx * dx + dy * dy) / pace + .32 * Math.min(turn, 2 * Math.PI - turn);
    if (team === 1) blue = Math.min(blue, eta);
    else red = Math.min(red, eta);
  }
  return Number.isFinite(blue) && Number.isFinite(red) ? red - blue : null;
}
