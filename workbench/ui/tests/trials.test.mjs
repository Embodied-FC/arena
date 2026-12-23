import assert from "node:assert/strict";
import test from "node:test";
import { beatsBest, shotTooClose, trialRecord } from "../trials.js";

test("only completed, well-formed trial scores qualify as records", () => {
  const trial = { status: "playing", score: 2, target: 3, elapsed_s: 12.5 };
  assert.equal(trialRecord(trial), null);
  trial.status = "finished";
  assert.deepEqual(trialRecord(trial), { score: 2, target: 3, elapsed_s: 12.5 });
  assert.equal(trialRecord({ ...trial, elapsed_s: NaN }), null);
  assert.equal(trialRecord({ ...trial, score: 4 }), null);
});

test("best records prioritize objectives and only time full completions", () => {
  const old = { score: 2, target: 3, elapsed_s: 11.2 };
  assert.equal(beatsBest({ ...old, elapsed_s: 9 }, old), false);
  const completion = { score: 3, target: 3, elapsed_s: 22.5 };
  assert.equal(beatsBest(completion, old), true);
  assert.equal(beatsBest({ ...completion, elapsed_s: 20 }, completion), true);
  assert.equal(beatsBest({ ...completion, elapsed_s: 25 }, completion), false);
});

test("custom shooting accepts the displayed 0.4 m gap at decimal coordinates", () => {
  const setup = { robot_x: 8.3, robot_y: 0, ball_x: 8.7, ball_y: 0 };
  assert.equal(shotTooClose(setup, 0.4), false);
  assert.equal(shotTooClose({ ...setup, ball_x: 8.69 }, 0.4), true);
});
