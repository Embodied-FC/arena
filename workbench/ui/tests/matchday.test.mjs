import assert from "node:assert/strict";
import test from "node:test";
import { liveMoment, matchingGoal, recordedFrames, touchSummary } from "../matchday.js";
import { atTime } from "../timeline.js";

const obs = (phase, generation, clock_s, score = [0, 0]) =>
  ({ generation, match: { phase, score, clock_s } });

test("quick game distinguishes kickoff, scoring across a referee restart, and a rematch", () => {
  const opened = obs("play", 1, .02);
  const beforeGoal = obs("play", 1, 13.04);
  const afterGoal = obs("play", 2, 13.08, [1, 0]);
  const throwIn = obs("play", 3, 33.8, [1, 0]);
  const finish = obs("finished", 3, 180, [1, 0]);
  assert.equal(liveMoment(null, opened), null);
  assert.deepEqual(liveMoment(obs("initial", 0, 0), opened), { kind: "kickoff" });
  assert.deepEqual(liveMoment(beforeGoal, afterGoal), { kind: "goal", team: 0, score: [1, 0], clock: 13.08 });
  assert.equal(liveMoment(afterGoal, throwIn), null);
  assert.deepEqual(liveMoment(throwIn, finish), { kind: "finish" });
  assert.deepEqual(liveMoment(finish, obs("play", 5, .02)), { kind: "kickoff" });
});

test("instant replay matches the scorer, authoritative score and clock", () => {
  const goal = { team: 1, score: [1, 2], clock: 9.02 };
  const earlier = { id: "7", kind: "goal", team: 1, score: [1, 1], clock: 8.9 };
  const stale = { id: "8", kind: "goal", team: 1, score: [1, 2], clock: 2 };
  const corner = { id: "9", kind: "out", team: 1, score: [1, 2], clock: 9 };
  const current = { id: "10", kind: "goal", team: 1, score: [1, 2], clock: 9 };
  assert.equal(matchingGoal([earlier, stale, corner], goal), null);
  assert.equal(matchingGoal([earlier, stale, corner, current], goal), current);
});

test("the final pre-placement frame plays through the goal across its generation change", () => {
  const frame = (generation, sim_time, x) => ({ generation, sim_time, poses: {}, ball: [x, 0, .11, 1, 0, 0, 0] });
  const captured = [frame(3, 9.00, 3.4), frame(3, 9.02, 3.6), frame(4, 9.04, 3.8)];
  const replay = recordedFrames(captured, 4);
  assert.deepEqual(replay.at(-1).ball, captured.at(-1).ball);
  assert.ok(Math.abs(atTime(replay, 9.03).ball[0] - 3.7) < 1e-8);
  assert.equal(captured.at(-1).generation, 4);
  assert.equal(recordedFrames(captured, 6).length, 0, "stale instant replay");
  assert.equal(recordedFrames(captured).length, 3, "earlier goals remain playable in the archive");
  assert.equal(recordedFrames([captured[2]]).length, 0);
  assert.equal(recordedFrames([captured[0], captured[2], frame(4, 9.06, 0)]).length, 0);
  assert.equal(recordedFrames([captured[0], { ...captured[1], ball: null }]).length, 0);
});

test("team totals distinguish zero touches from incomplete telemetry", () => {
  const teams = { blue_1: 1, blue_2: 1, red_1: 2, red_2: 2 };
  const touches = { blue_1: 0, blue_2: 3, red_1: 7, red_2: 2 };
  assert.deepEqual(touchSummary(touches, teams, "blue_1"), { personal: 0, sides: [3, 9] });
  assert.deepEqual(touchSummary({ blue_1: 7, red_1: 0, red_2: 0 }, teams, "blue_2"),
    { personal: null, sides: [null, 0] });
  assert.equal(touchSummary(null, teams, "blue_1"), null);
});
