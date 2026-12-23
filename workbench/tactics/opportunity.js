import {receive} from "./receive.js";
import {lane} from "./lane.js";
import {transition} from "./transition.js";
import {threat} from "./threat.js";

// A composite review score; these factors are not independent probabilities.
export function opportunity(state, x, y, d, v) {
  const reception = receive(state, x, y, d, v);
  return reception && reception * lane(state, x, y, d, v) * transition(state, d) * threat(state, x, y);
}
