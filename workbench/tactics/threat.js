export function threat({goal, goalHalfWidth: half}, x, y) {
  const dx = Math.abs(goal - x);
  const angle = Math.atan2(2 * half * dx, dx * dx + y * y - half * half);
  return Math.sqrt(angle / Math.PI) / (1 + (dx * dx + y * y) / 196);
}
