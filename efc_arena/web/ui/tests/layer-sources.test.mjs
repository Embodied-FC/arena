import { test } from "node:test";
import assert from "node:assert/strict";
import { makeLiveSource } from "../../layers/sources/live.js";
import { inspectionSnapshot, poseReplaySnapshot, replaySnapshot } from "../../layers/sources/replay.js";

const field = { type: "custom", length: 22, width: 14, goal_width: 2.3 };
const teams = { blue: 1, red: 2 };
const state = (t = 2, generation = 5) => ({
  field, teams, player_numbers: { blue: 4, red: 8 },
  sim_time_s: t, clock_s: 3, generation, phase: "play", score: [2, 0],
  robots: {
    blue: { x: -t, y: 1, yaw: .4, upright_cos: 1, can_act: true },
    red: { x: 3, y: 2, yaw: -.7, upright_cos: .3, can_act: false },
  },
  ball: [t, -3, .1],
});

test("live frames follow the observer poll, preserving valid temporal pairs", () => {
  const feed = makeLiveSource();
  assert.equal(feed.update(state()).previous, undefined);
  assert.equal(feed.update(state(2.02)).previous, undefined);
  let snapshot = feed.update(state(2.08));
  assert.equal(snapshot.source, "live");
  assert.deepEqual(snapshot.frame.ball, [2.08, -3]);
  assert.deepEqual(snapshot.frame.players.red, { pose: [3, 2, -.7], upright: false, can_act: false });
  assert.equal(snapshot.previous.t, 2.02);
  assert.equal(feed.update(state(2.08)).previous.t, 2.02);
  assert.equal(feed.update(state(2.12, 6)).previous, undefined);
  assert.equal(feed.update(state(2.39, 6)).previous, undefined);
  assert.equal(feed.update({ ...state(2.45, 6), half: 2 }).previous, undefined);
  assert.equal(feed.update({ ...state(2.49, 6), half: 2 }).previous.t, 2.45);
  assert.equal(feed.update({ ...state(2.53, 6), half: 2, blue_defends: "left" }).previous, undefined);
  feed.reset();
  assert.equal(feed.update({ ...state(2.53, 6), half: 2 }).previous, undefined);
});

test("spectator source neither accepts player observations nor forwards private inspection", () => {
  const feed = makeLiveSource();
  assert.equal(feed.update({ robot_id: "blue", match: { phase: "play" }, ball: { visible: false } }), null);
  const publicFrame = feed.update({
    ...state(), ball: null, teams: { blue: 17, red: 23 },
    inspection: { red: { frame: { observation: "private" } } },
  });
  assert.equal(publicFrame.frame.ball, null);
  assert.deepEqual(publicFrame.teams, teams);
  assert.equal(Object.hasOwn(publicFrame, "inspection"), false);
});

test("a 3D inspection pins the pose stream, not the independently polled live state", () => {
  const feed = makeLiveSource();
  const live = feed.update({...state(), blue_defends: "left"});
  const pose = {
    sim_time: 2.08, clock: 3.08, score: [2, 0], generation: 5, half: 1, blue_defends: "left",
    poses: { blue: [-2.1, 1, .7, 1, 0, 0, 0], red: [3, 2, .7, 1, 0, 0, 0] },
    can_act: { blue: false, red: true }, ball: [2.3, -3, .1, 1, 0, 0, 0],
  };
  const held = inspectionSnapshot(live, pose);
  feed.update(state(2.2));
  assert.equal(held.frame.t, 2.08);
  assert.deepEqual(held.frame.ball, [2.3, -3]);
  assert.deepEqual(held.frame.players.blue, {pose: [-2.1, 1, 0], upright: true, can_act: false});
  assert.equal(held.previous.t, 2);
  assert.equal(inspectionSnapshot(live, {...pose, generation: 4}), null);
  assert.equal(inspectionSnapshot(live, {...pose, half: 2}), null);
  assert.equal(inspectionSnapshot(live, {...pose, blue_defends: "right"}), null);
  assert.equal(inspectionSnapshot(live, {...pose, ground_polygon: []}), null);
  assert.equal(inspectionSnapshot(live, {robots: state().robots, generation: 5, sim_time: 2}), live);
});

test("referee pause shows eligibility on resume and preserves penalties and restart rights", () => {
  const feed = makeLiveSource();
  const data = state();
  data.paused = true;
  data.robots.blue.can_act = data.robots.red.can_act = false;
  const snapshot = () => Object.values(feed.update(data).frame.players).map(player => player.can_act);
  assert.deepEqual(snapshot(), [true, true]);
  data.penalties = { blue: "illegal_position" };
  assert.deepEqual(snapshot(), [false, true]);
  data.penalties = {};
  data.restrict_set_play = true;
  data.set_play_team = 0;
  assert.deepEqual(snapshot(), [true, false]);
  data.playtest_clock = { mode: "paused", paused: true };
  assert.deepEqual(snapshot(), [false, false]);
});

test("review reads the chosen analysis frame, retains half direction, and never borrows a future sample", () => {
  const player = x => ({ pose: [x, -x, 1], upright: true, can_act: true, decision: { intent: "shoot" } });
  const recording = {
    field, teams, half: 1,
    frames: [
      { t: 1, half: 1, generation: 7, players: { blue: player(1) }, ball: [1, 1] },
      { t: 1.1, half: 2, blue_defends: "left", generation: 7,
        players: { blue: player(2), red: { pose: [2, 3] } }, ball: [2, 2] },
      { t: 1.2, half: 2, blue_defends: "left", generation: 7, players: { blue: player(3) }, ball: [3, 3] },
    ],
  };
  const snapshot = replaySnapshot(recording, 1);
  assert.equal(snapshot.source, "replay");
  assert.equal(snapshot.half, 2);
  assert.equal(snapshot.blue_defends, "left");
  assert.equal(snapshot.previous, undefined);
  assert.deepEqual(snapshot.frame.ball, [2, 2]);
  assert.deepEqual(snapshot.frame.players, { blue: { pose: [2, -2, 1], upright: true, can_act: true } });
  assert.equal(replaySnapshot(recording, 2).previous.t, 1.1);
  assert.equal(replaySnapshot(recording, 3), null);
});

test("instant replay uses packed replay poses and exact recorded eligibility, independent of live play", () => {
  const sample = {
    sim_time: 1, generation: 2, half: 2, blue_defends: "left", clock: .8, score: [0, 1],
    poses: { blue: [3, 4, .7, Math.SQRT1_2, 0, 0, Math.SQRT1_2], red: [6, 7, .2, 0, 1, 0, 0] },
    ball: [4, 2, .11, 1, 0, 0, 0], can_act: { blue: false, red: true },
  };
  const snapshot = poseReplaySnapshot({ ...state(), blue_defends: "right" }, sample, { ...sample, sim_time: .9 });
  assert.equal(snapshot.previous.t, .9);
  assert.equal(snapshot.frame.generation, 2);
  assert.equal(snapshot.half, 2);
  assert.equal(snapshot.blue_defends, "left");
  assert.deepEqual(snapshot.frame.ball, [4, 2]);
  assert.deepEqual(snapshot.frame.players, {
    blue: { pose: [3, 4, Math.PI / 2], upright: true, can_act: false },
    red: { pose: [6, 7, 0], upright: false, can_act: true },
  });
  assert.deepEqual(snapshot.score, [0, 1]);
  assert.equal(poseReplaySnapshot(state(), { ...sample, score: undefined }), null);
  assert.equal(poseReplaySnapshot(state(), { ...sample, ground_polygon: [] }), null);
});
