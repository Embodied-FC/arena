import assert from "node:assert/strict";
import test from "node:test";
import { validFieldLayer } from "../../layers/field-layers.js";
import { createFacts } from "../../layers/facts.js";

const field = { length: 18, width: 12 }, teams = { blue: 1, red: 2 };
const footprint = [[-4, -1], [0, -3], [1, 2], [-4, 0]];
const frame = (t, ball, extra = {}) => ({
  t, generation: 1, half: 1, ball, score: [0, 0],
  players: { blue: { pose: [-5, -3, 0], vision: footprint }, red: { pose: [5, 3, 0] } },
  ...extra,
});
const view = sample => ({ field, teams, half: sample.half, score: sample.score, frame: sample });
const packed = sample => ({
  generation: sample.generation, half: sample.half, sim_time: sample.t,
  ball: sample.ball, score: sample.score, ball_touches: sample.ball_touches,
  poses: Object.fromEntries(Object.entries(sample.players).map(([id, p]) => [id, p.pose.slice(0, 2)])),
});
const layers = (facts, sample, options) => Object.fromEntries(
  facts.entries(view(sample), options).map(entry => [entry.id, entry]));
const touch = (sim_time_s, position, extra = {}) => ({ robot_id: "blue", sim_time_s, position, ...extra });
const sum = group => group.entries[0]?.value.values.reduce((sum, n) => sum + n, 0) ?? 0;

test("live, packed replay and analysis render the same recorded positions and touches", () => {
  const facts = createFacts();
  const contact = touch(.1, [-2, 1]);
  const frames = [frame(0, [-3, 0]), frame(.1, [-2, 1], { ball_touches: [contact] }),
    frame(.2, [0, 1], { ball_touches: [contact] })];
  for (const sample of frames) facts.update(view(sample), sample);
  const last = frames.at(-1);
  // The packed replay has the same positions, without a reported camera footprint.
  const live = layers(facts, last);
  const instant = layers(facts, last, { poses: frames.map(packed) });
  const analysis = layers(facts, last, { recording: { frames }, index: 2 });
  for (const id of ["activity", "ball", "touches"]) {
    assert.deepEqual(instant[id].entries, live[id].entries);
    assert.deepEqual(analysis[id].entries, live[id].entries);
    for (const { type, value } of analysis[id].entries) assert.ok(validFieldLayer(type, value));
  }
  assert.deepEqual(analysis.ball.entries[0].value, [[-3, 0], [-2, 1], [0, 1]]);
  assert.equal(sum(analysis.touches), 1, "a repeated contact is still one contact");
  assert.deepEqual(analysis.sight.entries[0].value, [...footprint, footprint[0]]);
  assert.deepEqual(instant.sight.entries, []);
  assert.equal(live.activity.entries[0].value.values.filter(Boolean).length, 2);
  const selected = layers(facts, last, { recording: { frames }, index: 2, robotId: "red" });
  assert.equal(selected.activity.entries[0].value.values.filter(Boolean).length, 1);
  assert.equal(sum(selected.touches), 0);
  assert.deepEqual(selected.sight.entries, []);
  const local = layers(facts, last, { local: true, robotId: "red", vision: footprint });
  assert.deepEqual(Object.keys(local), ["sight"]);
  assert.deepEqual(local.sight.entries[0].value, [...footprint, footprint[0]]);
  assert.deepEqual(layers(facts, last, { local: true, robotId: "red" }).sight.entries, []);
});

test("instant replay seeking backwards excludes future interpolated frames and live history", () => {
  const facts = createFacts();
  const old = frame(1, [-2, 0]), current = frame(1.1, [-1, 0], { ball_touches: [touch(1.2, [3, 2])] });
  const future = frame(1.2, [3, 2], { ball_touches: [touch(1.2, [3, 2])] });
  for (const sample of [old, current, future]) facts.update(view(sample), sample);
  const recording = { frames: [old, current, future] };
  const instant = { poses: recording.frames.map(packed) };
  assert.equal(sum(layers(facts, future, instant).touches), 1);
  const seek = { ...current, t: 1.15, ball: [1, 1] };
  const back = layers(facts, seek, instant);
  assert.deepEqual(back.ball.entries[0].value, [[-2, 0], [-1, 0]]);
  assert.deepEqual(back.touches.entries, []);
  assert.deepEqual(layers(facts, current, { recording, index: 1 }).touches.entries, []);
  assert.deepEqual(layers(facts, current).ball.entries[0].value, [[-2, 0], [-1, 0]]);

  facts.update(view(old), old); // Live rewound without changing generation.
  assert.deepEqual(layers(facts, old).ball.entries, []);
  facts.update(view(current), current);
  assert.equal(sum(layers(facts, current).touches), 0);
  assert.deepEqual(layers(facts, current).ball.entries[0].value, [[-2, 0], [-1, 0]]);
  const rewound = { frames: [old, current, future, old, current] };
  assert.deepEqual(layers(facts, current, { recording: rewound, index: 4 }).ball.entries[0].value,
    [[-2, 0], [-1, 0]]);
});

test("history stops on generation and half changes, even when times overlap", () => {
  const facts = createFacts();
  const frames = [
    frame(2, [-4, 0]),
    frame(2.1, [-3, 0], { ball_touches: [touch(2, [-3, 0])] }),
    frame(2.2, [-2, 0], { generation: 2 }),
    frame(2.3, [-1, 0], { generation: 2, ball_touches: [touch(2.25, [-1, 0])] }),
    frame(2.1, [1, 0], { generation: 2, half: 2 }),
    frame(2.2, [2, 0], { generation: 2, half: 2 }),
  ];
  const recording = { frames };
  const poses = frames.map(packed);
  for (const [index, sample] of frames.entries()) {
    facts.update(view(sample), sample);
    const analysis = layers(facts, sample, { recording, index });
    assert.deepEqual(layers(facts, sample, { poses, index }).ball.entries, analysis.ball.entries);
    assert.deepEqual(layers(facts, sample).ball.entries, analysis.ball.entries);
  }
  const last = frames.at(-1);
  assert.deepEqual(layers(facts, last, { recording, index: 5 }).ball.entries[0].value, [[1, 0], [2, 0]]);
  assert.deepEqual(layers(facts, last).touches.entries, []);
  assert.deepEqual(layers(facts, last, { recording, index: 5 }).touches.entries, []);
  facts.reset();
  assert.deepEqual(layers(facts, last).ball.entries, []);
});

test("seat and generation limit contacts and archived vision at the cursor", () => {
  const facts = createFacts();
  const old = frame(2, [-4, 0], { ball_touches: [touch(2, [-4, 0], { generation: 1 })] });
  const next = frame(2.1, [-3, 0], {
    generation: 2,
    ball_touches: [
      touch(2, [-4, 0], { generation: 1 }),
      touch(2.05, [-3, 0], { generation: 2 }),
      touch(2.05, [3, 0], { generation: 2, robot_id: "red" }),
      touch(2.05, [-2, 0], { generation: 3 }),
    ],
    players: {
      blue: { pose: [-3, 0, 0], vision: footprint, observation: { generation: 3, sim_time: 2.1 } },
      red: { pose: [3, 0, 0], vision: footprint, observation: { generation: 2, sim_time: 2.2 } },
    },
  });
  const recording = { frames: [old, next] };
  for (const sample of recording.frames) facts.update(view(sample), sample);
  for (const source of [{ recording, index: 1 }, { poses: recording.frames.map(packed) }, {}]) {
    assert.equal(sum(layers(facts, next, source).touches), 2);
    assert.equal(sum(layers(facts, next, { ...source, robotId: "blue" }).touches), 1);
    assert.equal(sum(layers(facts, next, { ...source, robotId: "red" }).touches), 1);
  }
  assert.deepEqual(layers(facts, next, { recording, index: 1 }).sight.entries, []);
  assert.deepEqual(layers(facts, old, { recording, index: 1 }).sight.entries, []);
  assert.deepEqual(layers(facts, old, { recording, index: 0, local: true, robotId: "blue" }).sight.entries[0].value,
    [...footprint, footprint[0]]);
});

test("bounded history expires positions and keeps long trajectories drawable", () => {
  const facts = createFacts();
  const frames = Array.from({ length: 2501 }, (_, i) => {
    const t = i / 50, x = t / 5 - 5;
    const players = { blue: { pose: [t < 20 ? -8 : 8, -1, 0] } };
    const ball_touches = (i === 50 || i === 1200 || i === 2450) ? [touch(t, [x, 0])] : [];
    return frame(t, [x, 0], { players, ball_touches });
  });
  for (const sample of frames) facts.update(view(sample), sample);
  const last = frames.at(-1);
  const result = layers(facts, last, { recording: { frames }, index: frames.length - 1 });
  assert.deepEqual(layers(facts, last).ball.entries, result.ball.entries);
  assert.equal(sum(result.touches), 2);
  assert.equal(sum(layers(facts, last).touches), 2);
  assert.equal(result.activity.entries[0].value.values.filter(Boolean).length, 1);
  const trail = result.ball.entries[0].value;
  assert.equal(trail.length, 128);
  assert.deepEqual(trail[0], frames[42 * 50].ball);
  assert.deepEqual(trail.at(-1), last.ball);
  assert.ok(validFieldLayer("trajectory", trail));
});

test("paused duplicates, missing ball samples and totals do not invent observations", () => {
  const facts = createFacts();
  const a = frame(0, [-3, 0]), b = frame(.1, null), c = frame(.2, [1, 0]),
    d = frame(.3, [2, 0], { players: { blue: { pose: [4, 0, 1] } } });
  for (const sample of [a, b, c, d, d, d]) facts.update(view(sample), { stats: { touches: { blue: 5 } } });
  const result = layers(facts, d);
  assert.deepEqual(result.ball.entries[0].value, [[1, 0], [2, 0]]);
  assert.ok(Math.abs(sum(result.activity) - .6) < 1e-8);
  assert.deepEqual(result.touches.entries, []);
  assert.equal(result.touches.reason, "此数据源未提供触球位置");
  assert.deepEqual(result.sight.entries, []);
});

test("analysis contact timestamps are checked against recorded physics time", () => {
  const frames = [
    frame(0, [-1, 0], { sim_time_s: 10, ball_touches: [touch(10, [-1, 0])] }),
    frame(.1, [0, 0], { sim_time_s: 10.1, ball_touches: [touch(10, [-1, 0]), touch(10.2, [1, 0])] }),
    frame(.2, [1, 0], { sim_time_s: 10.2, ball_touches: [touch(10.2, [1, 0])] }),
  ];
  const facts = createFacts(), recording = { frames };
  assert.equal(sum(layers(facts, frames[1], { recording, index: 1 }).touches), 1);
  assert.equal(sum(layers(facts, frames[2], { recording, index: 2 }).touches), 2);
});
