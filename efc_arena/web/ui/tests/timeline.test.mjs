import assert from "node:assert/strict";
import test from "node:test";
import { atTime, FrameBudget, samplePose, StudioPoseHistory } from "../timeline.js";

const first = {
  generation: 1, sim_time: 0, ball: [0, 0, .11, 1, 0, 0, 0],
  poses: { a: [0, 0, 1, 1, 0, 0, 0, .1], b: [1, 0, 1, 1, 0, 0, 0] },
};
const next = {
  generation: 1, sim_time: .02, ball: null,
  poses: { a: [.2, 0, 1, -1, 0, 0, 0, .5] },
};

test("live interpolation preserves quaternion sign equivalence and never revives hidden objects", () => {
  const middle = samplePose(first, next, .5);
  assert.deepEqual(middle.poses, { a: [.1, 0, 1, 1, 0, 0, 0, .3] });
  assert.equal(middle.ball, null);
  assert.equal(atTime([first, next], -1), first);
  assert.equal(atTime([first, next], 1), next);
});

test("live placement, long stalls and restarts snap to the new state", () => {
  const ball = [4, 0, .11, 1, 0, 0, 0];
  assert.deepEqual(samplePose(first, { ...next, ball }, .5).ball, ball);
  for (const delta of [{ generation: 2 }, { sim_time: .3 }, { sim_time: -.1 }]) {
    assert.deepEqual(samplePose(first, { ...next, ...delta }, .2).poses, next.poses);
  }
});

test("continuous replay timestamps interpolated poses at the cursor and keeps left frame metadata", () => {
  const left = { ...first, seq: 10, score: [0, 0], clock: 1, can_act: { a: true }, ball_touches: [], recorded: true };
  const right = {
    ...next, seq: 11, score: [1, 0], clock: 1.02, can_act: { a: false }, ball_touches: [{ robot_id: "a" }],
    ball: [.2, 0, .11, 1, 0, 0, 0], poses: { ...first.poses, ...next.poses }, recorded: true,
  };
  const middle = atTime([left, right], .01);
  assert.equal(middle.sim_time, .01);
  assert.equal(middle.seq, 10);
  assert.equal(middle.recorded, false);
  assert.deepEqual(middle.ball, [.1, 0, .11, 1, 0, 0, 0]);
  assert.deepEqual(middle.poses.a, [.1, 0, 1, 1, 0, 0, 0, .3]);
  assert.deepEqual(middle.score, [0, 0]);
  assert.deepEqual(middle.can_act, { a: true });
  assert.deepEqual(middle.ball_touches, []);
  assert.equal(middle.clock, 1.01);
  assert.equal(atTime([left, right], .02), right);
});

test("seeking before a new generation holds the real previous frame until the boundary", () => {
  const start = { ...first, sim_time: 1, half: 1, blue_defends: "negative" };
  const left = { ...start, sim_time: 1.1, ball: [.3, 0, .11, 1, 0, 0, 0] };
  const restart = { ...left, sim_time: 1.2, generation: 2, ball: [4, 0, .11, 1, 0, 0, 0] };
  const frames = [start, left, restart];
  assert.equal(atTime(frames, 1.15), left);
  assert.equal(atTime(frames, 1.2), restart);
});

test("replay holds the whole left frame across stalls, placements and visibility changes", () => {
  const left = { ...first, half: 1, blue_defends: "negative" };
  for (const delta of [
    { sim_time: .2 }, { half: 2 }, { blue_defends: "positive" },
    { ball: [4, 0, .11, 1, 0, 0, 0] }, { ball: null },
    { poses: { ...first.poses, a: [4, 0, 1, 1, 0, 0, 0, .1] } },
    { poses: { a: first.poses.a } },
  ]) {
    const right = { ...left, sim_time: .1, ...delta };
    assert.equal(atTime([left, right], .05), left);
    assert.equal(atTime([left, right], right.sim_time), right);
  }
});

test("Studio can sample a past pose while the same stream advances", () => {
  const history = new StudioPoseHistory();
  const frame = (sim_time, x) => ({ ...first, sim_time, poses: { a: [x, 0, 1, 1, 0, 0, 0] } });
  history.capture(frame(1, 0));
  assert.equal(history.at(1.01, 1).status, "waiting");
  history.capture(frame(1.02, .2));
  const frozen = history.at(1.01, 1).frame;
  assert.equal(frozen.sim_time, 1.01);
  assert.equal(frozen.poses.a[0], .1);
  history.capture(frame(1.04, .4));
  assert.deepEqual(history.at(1.01, 1).frame, frozen);
  history.capture(frame(61.03, 0));
  assert.deepEqual(history.at(1.01, 1), { status: "unavailable", reason: "outside-window" });
});

test("Studio rejects stream gaps and generation crossings but preserves exact boundary poses", () => {
  const history = new StudioPoseHistory();
  const frame = (sim_time, generation = 1) => ({ ...first, sim_time, generation });
  const before = frame(.34), after = frame(.34, 2);
  for (const item of [frame(0), frame(.32), before]) history.capture(item);
  assert.equal(history.at(.34).frame, before);
  assert.equal(history.capture(after), "generation");
  history.capture(frame(.36, 2));
  assert.deepEqual(history.at(.1), { status: "unavailable", reason: "missing-frame" });
  assert.deepEqual(history.at(.34), { status: "unavailable", reason: "ambiguous-generation" });
  assert.equal(history.at(.340004, 1).frame, before);
  assert.equal(history.at(.34, 2).frame, after);
  assert.equal(history.at(.32).frame.generation, 1);
  assert.equal(history.at(.36).frame.generation, 2);
  assert.equal(history.at(.35, 1).reason, "generation");
  assert.equal(history.at(.35, 2).frame.generation, 2);
  assert.equal(history.capture(frame(0, 3)), "reset");
  assert.equal(history.at(.34, 2).reason, "generation");
  assert.equal(history.at(0, 3).frame.generation, 3);
});

test("120ms floating boundaries interpolate and slightly longer gaps do not", () => {
  for (const [start, end] of [[0, .12], [.02, .14], [1, 1.12], [40, 40.12]]) {
    const left = { ...first, sim_time: start, poses: { a: [0, 0, 1, 1, 0, 0, 0] } };
    const right = { ...left, sim_time: end, poses: { a: [.2, 0, 1, 1, 0, 0, 0] } };
    const middle = (start + end) / 2;
    assert.ok(Math.abs(samplePose(left, right, .5).poses.a[0] - .1) < 1e-10);
    assert.ok(Math.abs(atTime([left, right], middle).poses.a[0] - .1) < 1e-10);
    const history = new StudioPoseHistory();
    history.capture(left);
    history.capture(right);
    const shown = history.at(middle, 1);
    assert.equal(shown.status, "shown");
    assert.equal(shown.frame.sim_time, middle);
    assert.ok(Math.abs(shown.frame.poses.a[0] - .1) < 1e-10);
  }
  const left = { ...first, sim_time: 1, poses: { a: [0, 0, 1, 1, 0, 0, 0] } };
  const over = { ...left, sim_time: 1.1201, poses: { a: [.2, 0, 1, 1, 0, 0, 0] } };
  assert.deepEqual(samplePose(left, over, .5).poses, over.poses);
  assert.equal(atTime([left, over], 1.06), left);
  const history = new StudioPoseHistory();
  history.capture(left);
  history.capture(over);
  assert.deepEqual(history.at(1.06, 1), { status: "unavailable", reason: "missing-frame" });
});

test("Studio history eviction does not leave one generation at an ambiguous instant", () => {
  const history = new StudioPoseHistory();
  history.capture(first);
  history.capture({ ...first, generation: 2 });
  assert.equal(history.at(0).reason, "ambiguous-generation");
  for (let i = 1; i <= 2999; i++) history.capture({ ...first, sim_time: i / 100, generation: 2 });
  assert.equal(history.at(0).reason, "outside-window");
  history.clear();
  assert.equal(history.at(0).status, "waiting");
});

test("frame budget adapts only in automatic mode and recovers gradually", () => {
  const budget = new FrameBudget();
  const batch = (dt, adaptive) => {
    for (let i = 0; i < 60; i++) budget.measure(dt, adaptive, 60);
  };
  batch(40, false);
  assert.equal(budget.scale, 1);
  batch(40, true);
  assert.equal(budget.fps, 25);
  assert.equal(budget.p95, 40);
  const low = budget.scale;
  assert.ok(low < 1);
  batch(1000 / 60, true);
  assert.ok(budget.scale > low && budget.scale < 1);
});
