import assert from "node:assert/strict";
import test from "node:test";
import {archivedEntries, replayFeatures, telemetryEntries} from "../../match/analysis-telemetry.js";

test("replay controls follow recorded sensor and private data availability", () => {
  const player = {pose: [0, 0, 0], upright: true, can_act: false, vision: [], visible: [], sees_ball: null};
  const frames = [{t: 1, generation: 3, players: {blue_1: player, red_1: player}}];
  assert.deepEqual(replayFeatures(frames), {sight: false, privateData: new Set(), geometricSeats: new Set(),
    visionSeats: new Set(), layerInputs: {observation: new Set(), telemetry: new Set()}});
  const sample = {...player, observation: {generation: 3, sim_time: 1.2, objects: []},
    vision: [[0, 0], [1, 0], [0, 1]]};
  const telemetry = {...player, telemetry_sim_time: 1.2, telemetry: {"example/speed": {type: "scalar", value: 0}}};
  frames.push({t: 1.1, generation: 2, players: {blue_1: sample, red_1: telemetry}});
  assert.deepEqual(replayFeatures(frames).layerInputs, {observation: new Set(), telemetry: new Set()});
  assert.deepEqual(replayFeatures(frames).visionSeats, new Set());
  frames.push({t: 1.2, generation: 3, players: {blue_1: sample, red_1: telemetry}});
  assert.deepEqual(replayFeatures(frames), {sight: true, privateData: new Set(["blue_1", "red_1"]),
    geometricSeats: new Set(["blue_1"]), visionSeats: new Set(["blue_1"]),
    layerInputs: {observation: new Set(["blue_1"]), telemetry: new Set(["red_1"])}});
});

test("archived controller fields stay opaque and independent of telemetry keys", () => {
  const decision = {candidates: "custom", role: ["arbitrary"], intent: "my label"};
  const observation = {state: 0};
  const player = {decision, observation, gait: {vendor: {left: 8}}, telemetry: {
    "example/timestamp": {type: "scalar", value: 0},
  }};
  assert.deepEqual(archivedEntries(player, null), [
    {key: "决策样本", type: "json", value: decision}, {key: "本机观测", type: "json", value: observation},
  ]);
  assert.equal(archivedEntries(player)[0].value, player.gait);
  assert.deepEqual(archivedEntries({decision: false}), [{key: "决策样本", type: "json", value: false}]);
});

test("typed entries retain all valid data, including zero and null, without inventing values", () => {
  const data = {
    "team/summary": {type: "text", value: "<img src=x onerror=alert(1)>"},
    "team/map": {type: "heatmap", value: {width: 1, height: 2, values: [-1, 1]}},
    "team/trajectory": {type: "trajectory", value: [[1, 2], [2, 3], [3, 4]]},
    "team/arrow": {type: "arrow", value: [[1, 2], [2, 3]]},
    "team/marker": {type: "marker", value: {point: [0, 0], label: "落点"}},
    "team/vectors": {type: "vector_field", value: {width: 1, height: 1, values: [[1, 0]]}},
    "team/error": {type: "vector", value: [1, 2, 3]},
    "team/speed": {type: "scalar", value: 0},
    "efc/decision": {type: "json", value: null},
    "bad vector": {type: "vector", value: [1, 2]},
    "team/bad_arrow": {type: "arrow", value: [[1, NaN], [2, 3]]},
    "team/bad_heatmap": {type: "heatmap", value: {width: 2, height: 2, values: [1]}},
    "team/invalid": {type: "unknown", value: null},
    "team/missing": {type: "json"},
  };
  const expected = ["efc/decision", "team/arrow", "team/error", "team/map", "team/marker", "team/speed",
    "team/summary", "team/trajectory", "team/vectors"];
  assert.deepEqual(telemetryEntries(data), expected.map(key => ({key, ...data[key]})));
  assert.deepEqual(telemetryEntries(null), []);
});
