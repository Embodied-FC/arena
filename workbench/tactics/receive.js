import {first, flight, sigmoid} from "./pass.js";

export function receive({receivers, defenders, pace}, x, y, d, v) {
  const ours = first(receivers, x, y, pace) + .28;
  const theirs = first(defenders, x, y, pace) + .28;
  const ball = flight(v, d);
  return sigmoid((ball + .45 - ours) / .45) * sigmoid((theirs - Math.max(ours, ball)) / .48);
}
