import { xy } from "./common.js";

const label = value => typeof value === "string" && value ? value : null;

// The private inspection shares the authorized match payload. Do not carry
// it into the public snapshot, propagate other seats, or join it to a replay.
export function debugSnapshot(snapshot, state, seat) {
  if (snapshot?.source !== "live" || !state?.playtest_clock || !seat ||
      !Object.hasOwn(snapshot.frame.players, seat) || !Object.hasOwn(state.inspection || {}, seat) ||
      snapshot.frame.generation !== state.generation || snapshot.frame.t !== state.sim_time_s) return snapshot;
  const { decision: plan, frame: control } = state.inspection[seat] || {};
  const { t, generation } = snapshot.frame;
  const planTime = plan?.sim_time_s;
  const decision = plan?.generation === generation && label(plan.intent) &&
    Number.isFinite(planTime) && Number.isFinite(plan.sample_time_s) &&
    planTime <= plan.sample_time_s + 1e-6 && planTime <= t + 1e-3 && t - planTime <= .6 ? {
      t: planTime,
      intent: plan.intent,
      receiver: Object.hasOwn(snapshot.teams, plan.receiver) ? plan.receiver : null,
      target: xy(plan.target),
      estimate: xy(plan.estimate),
      ballSource: label(plan.ball_source),
    } : null;
  const observation = control?.observation, commandTime = observation?.sim_time_s;
  const command = observation?.seat === seat && observation.generation === generation &&
    Number.isFinite(commandTime) && commandTime <= t + 1e-3 && t - commandTime <= .5 ? {
      t: commandTime,
      requested: label(control.requested?.skill),
      executing: label(control.executing?.skill),
    } : null;
  return { ...snapshot, source: "debug", debug: { seat, decision, command } };
}
