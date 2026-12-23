import assert from "node:assert/strict";
import test from "node:test";
import { atTime, FrameBudget, samplePose } from "../timeline.js";

const first = {
  generation: 1, sim_time: 0, ball: [0, 0, .11, 1, 0, 0, 0],
  poses: { a: [0, 0, 1, 1, 0, 0, 0, .1], b: [1, 0, 1, 1, 0, 0, 0] },
};
const next = {
  generation: 1, sim_time: .02, ball: null,
  poses: { a: [.2, 0, 1, -1, 0, 0, 0, .5] },
};

test("interpolation preserves quaternion sign equivalence, never revives hidden objects", () => {
  const middle = atTime([first, next], .01);
  assert.deepEqual(middle.poses, { a: [.1, 0, 1, 1, 0, 0, 0, .3] });
  assert.equal(middle.ball, null);
  assert.equal(atTime([first, next], -1), first);
  assert.equal(atTime([first, next], 1), next);
});

test("placement, long stalls and restarts snap to the new state", () => {
  const ball = [4, 0, .11, 1, 0, 0, 0];
  assert.deepEqual(samplePose(first, { ...next, ball }, .5).ball, ball);
  for (const delta of [{ generation: 2 }, { sim_time: .3 }, { sim_time: -.1 }]) {
    assert.deepEqual(samplePose(first, { ...next, ...delta }, .2).poses, next.poses);
  }
});

test("the scoreboard changes only when replay reaches the scoring frame", () => {
  const frames = [{ ...first, score: [0, 0], clock: 1 }, { ...next, score: [1, 0], clock: 1.02 }];
  assert.deepEqual(atTime(frames, .01).score, [0, 0]);
  assert.equal(atTime(frames, .01).clock, 1.01);
  assert.deepEqual(atTime(frames, .02).score, [1, 0]);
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
