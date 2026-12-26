import assert from "node:assert/strict";
import test from "node:test";
import {setImmediate as nextTurn} from "node:timers/promises";
import {makeLiveLayers} from "../../match/live-layers.js";
import {mountLayerView} from "../../layers/view.js";

const pose = (sim_time, generation = 1) => ({generation, sim_time});
const sample = (time, name, id = "blue_1", generation = 1) => ({...pose(time, generation), players: name ? {
  [id]: {...pose(time, generation), telemetry: {[name]: {type: "marker", value: {point: [1, 1]}}}},
} : {}});
const snapshot = (sim_time_s, attributes) => ({telemetry_available: true, generation: 1, sim_time_s, ...attributes});
const vision = [[0, 0], [3, -1], [3, 1]];
const camera = (time, generation = 1) => ({
  vision, observation: {...pose(time, generation), sensor_generation: 9, self_pose: [0, 0, 0], objects: [], lines_robot: []},
});

function readKeys(layers, frame, recording, cursor) {
  const playback = frame ? {frame, recording, cursor} : undefined;
  return Object.keys(layers.read(playback).row?.telemetry || {});
}

test("live telemetry and observation use their own sample time, seat and match generation", async t => {
  let reply = sample(1, "team/start");
  reply = {...reply, sim_time: 1.3, players: {blue_1: {...reply.players.blue_1, ...camera(1.25)}}};
  t.mock.method(globalThis, "fetch", async () => Response.json(reply));
  const layers = makeLiveLayers({getHeaders: () => ({}), onChange() {}});
  t.after(layers.reset);
  layers.update(snapshot(.99), "blue_1");
  layers.setPolling(true);
  await nextTurn();
  assert.equal(layers.read().privateAccess, true);
  assert.equal(layers.read().observation, undefined);
  assert.deepEqual(readKeys(layers), []);
  layers.update(snapshot(1), "blue_1");
  assert.deepEqual(readKeys(layers), ["team/start"]);
  assert.equal(layers.read().observation, undefined);
  layers.update(snapshot(1.25), "blue_1");
  assert.deepEqual(layers.read().observation, camera(1.25).observation);
  assert.deepEqual(layers.read().vision, vision);
  // A 3D pose may lag behind the public state poll; the caller can name the
  // displayed or frozen frame instead of borrowing a newer camera sample.
  assert.equal(layers.read(null, {generation: 1, t: 1.2}).observation, undefined);
  assert.equal(layers.read(null, {generation: 2, t: 1.25}).row, null);
  assert.equal(layers.read(null, {generation: null, t: 1.25}).row, null);
  layers.update(snapshot(1.51), "blue_1");
  assert.deepEqual(readKeys(layers), []);
  assert.equal(layers.read().observation.sim_time, 1.25);
  layers.update(snapshot(1.76), "blue_1");
  assert.equal(layers.read().observation, undefined);
  await nextTurn();

  reply = sample(2, "red/private", "red_1");
  reply.players.red_1 = {...reply.players.red_1, ...camera(2)};
  layers.update(snapshot(2), "blue_1");
  await nextTurn();
  assert.equal(layers.read().observation, undefined);
  assert.equal(layers.read().vision, undefined);
  assert.deepEqual(readKeys(layers), []);
  reply.players.blue_1 = {...pose(2.1), ...camera(2.1, 2)};
  reply.sim_time = 2.1;
  layers.update(snapshot(2.1), "blue_1");
  await nextTurn();
  assert.equal(layers.read().observation, undefined);
  assert.equal(layers.read().vision, undefined);
});

test("instant replay uses the cursor, observes paused clears and forgets samples after access loss", async t => {
  let reply = sample(1, "team/start");
  const requests = t.mock.method(globalThis, "fetch", async () => Response.json(reply));
  const layers = makeLiveLayers({getHeaders: () => ({}), onChange() {}});
  t.after(layers.reset);
  const update = time => layers.update(snapshot(time), "blue_1");
  const frames = [pose(1), pose(1.1)];
  update(.95);
  assert.equal(requests.mock.callCount(), 0);
  layers.setPolling(true);
  await nextTurn();
  assert.deepEqual(readKeys(layers), []);
  update(1);
  assert.deepEqual(readKeys(layers), ["team/start"]);
  await nextTurn();
  layers.capture(frames[0]);
  reply = sample(1.1, "team/next");
  update(1.1);
  await nextTurn();
  layers.capture(frames[1]);
  assert.deepEqual(readKeys(layers), ["team/next"]);
  assert.deepEqual(readKeys(layers, frames[1], frames, 1.05), ["team/start"]);
  assert.deepEqual(readKeys(layers, frames[1], frames, 1.1), ["team/next"]);
  // The paused match sends no new pose when the program clears its layers.
  reply = sample(1.1, null);
  update(1.1);
  await nextTurn();
  assert.deepEqual(readKeys(layers), []);
  assert.deepEqual(readKeys(layers, frames[1], frames, 1.1), []);
  assert.deepEqual(readKeys(layers, frames[1], frames, 1.05), ["team/start"]);
  const epoch = layers.read().epoch;
  layers.update(snapshot(1.1, {telemetry_available: false}), "blue_1");
  assert.notEqual(layers.read().epoch, epoch);
  assert.equal(layers.read().privateAccess, false);
  assert.equal(layers.read().debugStatus, undefined);
  update(1.1);
  assert.deepEqual(readKeys(layers, frames[0], frames, 1), []);
});

test("seat changes and a telemetry rejection discard in-flight samples and cannot leak history", async t => {
  const pending = [];
  const fetch = t.mock.method(globalThis, "fetch", (url, options) => new Promise(resolve => pending.push({url, options, resolve})));
  const layers = makeLiveLayers({getHeaders: () => ({Authorization: "Bearer test"}), onChange() {}});
  t.after(layers.reset);
  const frame = pose(1);
  layers.update(snapshot(1), "blue_1");
  layers.setPolling(true);
  layers.select("red_1");
  assert.equal(pending[0].options.signal.aborted, true);
  assert.equal(pending[1].url, "/api/referee/telemetry?robot_id=red_1");
  assert.equal(pending[1].options.headers.Authorization, "Bearer test");
  pending[1].resolve(Response.json(sample(1, "red/private", "red_1")));
  await nextTurn();
  layers.capture(frame);
  pending[0].resolve(Response.json(sample(1, "blue/private")));
  await nextTurn();
  assert.deepEqual(readKeys(layers), ["red/private"]);
  assert.deepEqual(readKeys(layers, frame, [frame], 1), ["red/private"]);
  layers.select("blue_1");
  assert.deepEqual(readKeys(layers), []);
  assert.deepEqual(readKeys(layers, frame, [frame], 1), []);
  pending[2].resolve(new Response(null, {status: 403}));
  await nextTurn();
  layers.update(snapshot(1), "red_1");
  assert.equal(fetch.mock.callCount(), 3);
  assert.equal(layers.read().debugStatus, undefined);
  assert.equal(layers.read().privateAccess, false);
  assert.deepEqual(readKeys(layers, frame, [frame], 1), []);
});

test("GC generation changes preserve the active replay until the match is reset", async t => {
  let generation = 1;
  const requests = t.mock.method(globalThis, "fetch", async () => {
    const reply = sample(1, `draw/gen${generation}`, "blue_1", generation);
    reply.players.blue_1 = {...reply.players.blue_1, ...camera(1, generation)};
    return Response.json(reply);
  });
  const layers = makeLiveLayers({getHeaders: () => ({}), onChange() {}});
  t.after(layers.reset);
  const update = () => layers.update(snapshot(1, {generation}), "blue_1");
  update();
  layers.setPolling(true);
  await nextTurn();
  const old = pose(1);
  layers.capture(old);
  layers.setPolling(false);
  update();
  assert.equal(requests.mock.callCount(), 1);
  assert.deepEqual(readKeys(layers), []);
  assert.deepEqual(readKeys(layers, old, [old], 1), ["draw/gen1"]);
  layers.setPolling(true);
  await nextTurn();
  assert.deepEqual(readKeys(layers), ["draw/gen1"]);
  const epoch = layers.read().epoch;
  const playback = { frame: old, cursor: 1, recording: [old] };
  generation = 2;
  update();
  assert.equal(layers.read().epoch, epoch);
  assert.deepEqual(readKeys(layers), []);
  assert.deepEqual(readKeys(layers, old, [old], 1), ["draw/gen1"]);
  assert.equal(layers.read(playback).observation.generation, 1);
  await nextTurn();
  assert.deepEqual(readKeys(layers), ["draw/gen2"]);
  assert.deepEqual(readKeys(layers, old, [old], 1), ["draw/gen1"]);
  assert.equal(layers.read(playback).observation.generation, 1);

  layers.reset(); // The match owner resets on a real rewind or session change.
  assert.notEqual(layers.read().epoch, epoch);
  update();
  assert.deepEqual(readKeys(layers, old, [old], 1), []);
  assert.equal(layers.read(playback).observation, undefined);
});

test("a delayed observation can annotate the matching pose and a paused clear only removes its own source", async t => {
  let reply = {...sample(1, "draw"), sim_time: 1.3};
  reply.players.blue_1 = {...reply.players.blue_1, ...camera(1.2)};
  t.mock.method(globalThis, "fetch", async () => Response.json(reply));
  const layers = makeLiveLayers({getHeaders: () => ({}), onChange() {}});
  t.after(layers.reset);
  const update = t => layers.update(snapshot(t), "blue_1");
  const frames = [pose(1.1), pose(1.2), pose(1.3)];
  const replay = time => layers.read({frame: frames[2], cursor: time, recording: frames});
  update(1.1);
  layers.setPolling(true);
  await nextTurn();
  layers.capture(frames[0]);
  layers.capture(frames[1]);
  assert.equal(replay(1.1).observation, undefined);
  assert.equal(replay(1.19).observation, undefined);
  assert.deepEqual(replay(1.2).vision, vision);
  layers.capture(frames[2]);
  reply = {...pose(1.3), paused: true, players: {blue_1: {...pose(1.2), ...camera(1.2)}}};
  update(1.2);
  await nextTurn();
  assert.deepEqual(readKeys(layers), ["draw"]);
  assert.equal(replay(1.3).row, null);
  assert.deepEqual(replay(1.3).vision, vision);
  update(1.3);
  assert.deepEqual(readKeys(layers), []);
  await nextTurn();
  reply = {...sample(1.3, "paused"), paused: true};
  update(1.3);
  await nextTurn();
  assert.equal(layers.read().vision, undefined);
  assert.equal(replay(1.3).observation, undefined);
  assert.deepEqual(Object.keys(replay(1.3).row.telemetry), ["paused"]);
  assert.deepEqual(replay(1.2).vision, vision);
  assert.deepEqual(Object.keys(replay(1.2).row.telemetry), ["draw"]);
  assert.equal(layers.read({frame: frames[1], cursor: 1.2, recording: [pose(1.2)]}).observation, undefined);
});

test("a failed connection hides live sensor data and an access rejection clears cached replay frames", async t => {
  let reply = sample(1, "blue/debug");
  reply.players.blue_1 = {...reply.players.blue_1, ...camera(1)};
  const fetch = t.mock.method(globalThis, "fetch", async () => reply instanceof Response ? reply : Response.json(reply));
  const layers = makeLiveLayers({getHeaders: () => ({}), onChange() {}});
  t.after(layers.reset);
  const frame = pose(1), replay = {frame, cursor: 1, recording: [frame]};
  layers.update(snapshot(1), "blue_1");
  layers.setPolling(true);
  await nextTurn();
  layers.capture(frame);
  layers.disconnected();
  layers.setPolling(false);
  layers.setPolling(true);
  assert.equal(fetch.mock.callCount(), 1);
  assert.equal(layers.read().observation, undefined);
  assert.deepEqual(layers.read(replay).vision, vision);
  layers.update(snapshot(1), "blue_1");
  await nextTurn();
  assert.deepEqual(layers.read().vision, vision);

  reply = new Response(null, {status: 403});
  layers.update(snapshot(1), "blue_1");
  await nextTurn();
  assert.equal(layers.read().privateAccess, false);
  assert.equal(layers.read(replay).vision, undefined);
  layers.update(snapshot(1, {generation: 2}), "blue_1");
  assert.equal(layers.read().privateAccess, false);
  layers.update(snapshot(1, {telemetry_available: false}), "blue_1");
  assert.equal(layers.read().privateAccess, false);
  reply = {...pose(1), players: {blue_1: {...pose(1), ...camera(1)}}};
  layers.update(snapshot(1), "blue_1");
  await nextTurn();
  assert.equal(layers.read().privateAccess, true);
  assert.deepEqual(layers.read().vision, vision);
  assert.equal(layers.read(replay).vision, undefined);
});

test("the layer view freezes private inputs at its displayed pose and releases them on revocation", async t => {
  const makeElement = () => Object.assign(new EventTarget(), {
    hidden: true, setAttribute() {}, toggleAttribute() {}, classList: {toggle() {}, remove() {}},
  });
  const elements = new Map();
  const element = id => elements.get(id) ?? elements.set(id, makeElement()).get(id);
  t.mock.method(globalThis, "fetch", async () => {
    const reply = {...sample(1, "draw"), sim_time: 1.3};
    reply.players.blue_1 = {...reply.players.blue_1, ...camera(1.2)};
    return Response.json(reply);
  });
  Object.defineProperty(globalThis, "document", {configurable: true, value: Object.assign(new EventTarget(), {
    getElementById: element, hidden: false,
  })});
  Object.defineProperty(globalThis, "window", {configurable: true, value: new EventTarget()});
  t.after(() => { delete globalThis.document; delete globalThis.window; });
  let rendered, purged = false;
  const scene = {status: "ready", frame: pose(1.1), latest: pose(1.15), setTacticalSurface() {}};
  const layers = makeLiveLayers({getHeaders: () => ({}), onChange: () => view.refresh()});
  t.after(layers.reset);
  const view = mountLayerView({
    field: makeElement(), getScene: () => scene,
    inspectPose: (_, frame) => ({snapshot: {frame: {generation: frame.generation, t: frame.sim_time}}}),
    makePanel: () => ({
      active: true, debugActive: true, render: input => { rendered = input; },
      update() {}, clearPrivate() { purged = true; },
    }),
    getPlugin() {}, getDebug: layers.read, onDebugDemand: layers.setPolling,
  });
  layers.update(snapshot(1.3), "blue_1");
  view.updateLive({snapshot: {frame: {generation: 1, t: 1.3}}, context: "match"});
  await nextTurn();
  assert.equal(rendered.privateAccess, true);
  assert.deepEqual(Object.keys(rendered.telemetry), ["draw"]);
  assert.equal(rendered.observation, undefined);

  const inspect = element("tactical-inspect");
  inspect.dispatchEvent(new Event("click"));
  assert.equal(rendered.snapshot.frame.t, 1.15);
  assert.equal(rendered.frozen, true);
  assert.equal(rendered.observation, undefined);
  scene.frame = scene.latest = pose(1.25);
  view.refresh();
  assert.equal(rendered.frozen, true);
  assert.equal(rendered.observation, undefined);
  inspect.dispatchEvent(new Event("click"));
  assert.equal(rendered.frozen, false);
  assert.deepEqual(rendered.vision, vision);
  inspect.dispatchEvent(new Event("click"));
  assert.equal(rendered.snapshot.frame.t, 1.25);
  assert.equal(rendered.observation.sim_time, 1.2);

  layers.update(snapshot(1.3, {telemetry_available: false}), "blue_1");
  view.refresh();
  assert.equal(purged, true);
  assert.equal(scene.inspectionPose, null);
  assert.equal(rendered.privateAccess, false);
  assert.equal(rendered.observation, undefined);
  assert.equal(rendered.vision, undefined);
});
