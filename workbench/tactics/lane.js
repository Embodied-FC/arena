import {first, flight, sigmoid} from "./pass.js";

const checkpoints = [.25, .5, .75];

// Separate in-flight interception from the race at the pass target.
export function lane({ball: [bx, by], defenders, contact, pace}, x, y, d, v) {
  let margin = contact < .9 ? (contact - .9) / pace : Infinity;
  for (const r of checkpoints) {
    const t = first(defenders, bx + r * (x - bx), by + r * (y - by), pace) + .28;
    margin = Math.min(margin, t - flight(v, r * d));
  }
  return sigmoid((margin - .08) / .42);
}
