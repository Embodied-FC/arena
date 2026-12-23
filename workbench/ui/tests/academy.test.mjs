import assert from "node:assert/strict";
import test from "node:test";
import { academyActions, evaluationRows, trajectoryLayout } from "../academy.js";

const enabled = (state, pending) =>
  Object.entries(academyActions(state, pending)).filter(([, available]) => available).map(([action]) => action);

test("new skills need training and the same run's evaluation before adoption or tryout", () => {
  const online = { available: true, studio: { available: true } };
  assert.deepEqual(enabled(online), ["train", "open-studio"]);
  assert.deepEqual(enabled({ ...online, run: { train: {} } }), ["train", "evaluate", "open-studio"]);
  const evaluated = { train: {}, evaluation: { lab: {}, arena: {} } };
  assert.deepEqual(enabled({ ...online, run: evaluated }), ["train", "adopt", "open-studio"]);
  assert.deepEqual(enabled({ ...online, run: { ...evaluated, adoption: {} } }), ["train", "tryout", "open-studio"]);
  assert.deepEqual(enabled({ ...online, run: evaluated }, "adopt"), []);
  assert.deepEqual(enabled({ ...online, active: { action: "evaluate" }, run: evaluated }), []);
  assert.deepEqual(enabled({ ...online, available: false }), ["open-studio"]);
});

test("comparison keeps the original gait separate and preserves missing vs. zero metrics", () => {
  const rows = evaluationRows({ success_rate: 1, fall_rate: 0, mean_episode_length: 128.5, mean_reward: 11.3172,
    zero_residual: { success_rate: 0.95, mean_episode_length: 129.2, mean_reward: 11.3181 } });
  assert.deepEqual(rows.map(({ baseline, candidate }) => [baseline, candidate]),
    [["95%", "100%"], ["—", "0%"], ["129.2", "128.5"], ["11.318", "11.317"]]);
  assert.deepEqual(evaluationRows({ success_rate: 1 }), []);
});

test("trace uses field units and preserves travel direction", () => {
  const points = [[0, -2, 0], [1, 0, 1], [null, 2, 0], [2, 2, 0]];
  const { field, coords } = trajectoryLayout(points, { length_m: 4, width_m: 2 });
  assert.deepEqual(field, { x: 23, y: 42.5, width: 294, height: 147 });
  assert.deepEqual(coords, [[23, 116], [170, 42.5], [317, 116]]);
  assert.deepEqual(trajectoryLayout(null).coords, []);
});
