import {prepareField, replayHeatInput} from "./field.js";
import {advantage} from "./control.js";
import {receive} from "./receive.js";
import {lane} from "./lane.js";
import {transition} from "./transition.js";
import {threat} from "./threat.js";
import {opportunity} from "./opportunity.js";
import {passSpeed} from "./pass.js";

export const HEAT_MODES = ["control", "receive", "lane", "transition", "threat", "opportunity"];

// Shared single-frame model for worker grids, point queries and replay.
export function createHeatModel(input, side) {
  const state = prepareField(input, side);
  const {ball, both, receivers, pace, active, sender, sigma} = state;
  const unavailable = "一方暂无可行动球员";
  const blocked = ball ? (both ? "" : unavailable) : "无球位";
  const noReceiver = blocked || (receivers.length ? "" : "无接应球员");
  const reasons = {
    threat: "", control: both ? "" : unavailable, transition: ball ? "" : "无球位",
    receive: noReceiver, opportunity: noReceiver, lane: blocked,
  };
  const reason = mode => reasons[mode] ?? noReceiver;
  function value(mode, x, y) {
    if (reason(mode)) return null;
    if (mode === "control") return advantage(active, x, y, pace);
    if (mode === "threat") return threat(state, x, y);
    const d = Math.hypot(x - ball[0], y - ball[1]);
    if (mode === "transition") return transition(state, d);
    const v = passSpeed(d);
    if (!v) return 0;
    if (mode === "receive") return receive(state, x, y, d, v);
    if (mode === "opportunity") return opportunity(state, x, y, d, v);
    return lane(state, x, y, d, v);
  }
  return {value, reason, sender, sigma};
}

export function heatModel(data, index, side) {
  return createHeatModel(replayHeatInput(data, index), side);
}
