export function transition({sigma}, d) {
  return Math.exp(-.5 * d * d / (sigma * sigma));
}
