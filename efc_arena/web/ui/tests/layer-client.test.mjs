import assert from "node:assert/strict";
import {setTimeout as nextTurn} from "node:timers/promises";
import test from "node:test";
import {runInNewContext} from "node:vm";
import {createLayerClient} from "../../layers/client.js";
import {renderGrid} from "../../layers/renderer.js";
import {MAX_DRAW_BYTES, MAX_DRAW_ENTRIES, WORKER_SCRIPT} from "../../layers/worker.js";

const field = {type: "2025_5v5", length: 16, width: 12, goal_width: 2.5};
const signed = {id: "balance", min: -4, max: 4, palette: "signed"};
const plugin = {
  manifest: {layers: [signed, {id: "arrival", min: 0, max: 5, palette: "sqrt"},
    {id: "perceived", input: "observation", output: "draw"},
    {id: "decision", input: "telemetry", output: "draw"},
    {...signed, id: "confidence", input: "observation"},
    {id: "overview", input: "match", output: "draw"},
  ], parameters: {
    pace: {min: 0, max: 3, default: 1},
  }},
  source: "function createModel() {}", parameters: {pace: 1}, profiles: {blue: {id: "workshop-profile"}},
};
function input(t) {
  return {
    field, teams: {blue: 1, red: 2},
    frame: {t, generation: 1, ball: [0, 2], players: {
      blue: {pose: [-2, 2, 0], upright: true, can_act: true, decision: {intent: "hold"}},
      red: {pose: [2, -2, Math.PI], upright: true, can_act: true},
    }, motion: "recorded poses"},
  };
}

function prepare(t, options) {
  const canvas = {getContext: () => ({
    createImageData: (cols, rows) => ({data: new Uint8ClampedArray(cols * rows * 4)}),
    putImageData() {}, clearRect() {},
  })};
  const previous = Object.getOwnPropertyDescriptor(globalThis, "document");
  Object.defineProperty(globalThis, "document", {configurable: true, value: {createElement: () => canvas}});
  const workers = [], updates = [];
  const client = createLayerClient(surface => updates.push(surface), {intervalMs: 0, ...options, createWorker() {
    const worker = {
      sent: [],
      postMessage(message) { this.sent.push(message); },
      terminate() { this.terminated = true; },
      respond(job = this.sent.at(-1), value = 3) {
        const {id, cols, rows} = job;
        this.onmessage({data: {id, values: new Float64Array(cols * rows).fill(value)}});
      },
      draw(entries, job = this.sent.at(-1)) {
        this.onmessage({data: {id: job.id, draw: JSON.stringify(entries)}});
      },
    };
    workers.push(worker);
    return worker;
  }});
  t.after(() => {
    client.clear();
    if (previous) Object.defineProperty(globalThis, "document", previous);
    else delete globalThis.document;
  });
  const room = {};
  return {client, canvas, workers, updates, request(frame, options) {
    return client.render(input(frame), 1, options?.mode ?? "balance", {key: String(frame), context: room, plugin, ...options});
  }};
}

test("raw samples interpolate field coordinates independently of the color scale", () => {
  const values = new Float64Array([-2, 2, 0, 6]);
  const dimensions = {cols: 2, rows: 2};
  const fixed = renderGrid({values}, dimensions, field, signed, "fixed");
  const auto = renderGrid({values}, dimensions, field, signed, "auto");
  assert.deepEqual(fixed.range, [-4, 4]);
  assert.deepEqual(auto.range, [-6, 6]);
  assert.deepEqual(fixed.peak, [4, -3]);
  assert.equal(fixed.sample(0, 0), 1.5);
  assert.equal(auto.sample(0, 0), 1.5);
  assert.equal(fixed.sample(8, -6), 6);
  assert.equal(fixed.sample(8.1, -6), null);
  assert.ok(fixed.pixels[0] > fixed.pixels[2]); // Negative: red.
  assert.ok(fixed.pixels[4] < fixed.pixels[6]); // Positive: blue.
  assert.ok(fixed.pixels[7] > auto.pixels[7]);
  const missing = renderGrid({values: new Float64Array([NaN, 2, 0, 6])}, dimensions, field, signed, "fixed");
  assert.equal(missing.pixels[3], 0);
  assert.equal(missing.sample(0, 0), null);
  assert.equal(missing.sample(4, 3), 2);
  const unavailable = renderGrid({reason: "无球位"}, dimensions, field, signed, "fixed");
  assert.equal(unavailable.pixels, null);
  assert.equal(unavailable.sample(0, 0), null);
  assert.equal(unavailable.reason, "无球位");
});

test("one frame runs at a time and only the latest frame stays queued", async t => {
  const {workers, updates, request} = prepare(t);
  assert.equal(request(0), null);
  await nextTurn();
  const worker = workers[0];
  const [init, first] = worker.sent;
  assert.deepEqual(init, {source: plugin.source, parameters: {pace: 1}, profiles: plugin.profiles});
  assert.equal(first.input.frame.motion, undefined);
  assert.equal(first.input.frame.players.blue.decision, undefined);
  assert.equal(first.input.frame.t, 0);
  // An absent predecessor must satisfy a Python formula's `previous is None`.
  assert.equal(first.input.previous, null);
  assert.equal(first.input.blue_defends, null);

  request(1);
  request(2);
  assert.equal(worker.sent.length, 2);
  worker.respond(first);
  assert.equal(updates[0].frame.t, 0);
  assert.equal(request(2), updates[0]);
  await nextTurn();
  assert.deepEqual(worker.sent.slice(1).map(job => job.input.frame.t), [0, 2]);
  request(3);
  request(2); // Seek back to the still-running frame; discard 3.
  worker.respond();
  await nextTurn();
  assert.deepEqual(worker.sent.slice(1).map(job => job.input.frame.t), [0, 2]);
  assert.equal(updates[1].frame.t, 2);
  assert.equal(updates[1].sample(0, 0), 3);
});

test("mode, parameters, scale and match changes cancel the previous sandbox", async t => {
  const {client, canvas, workers, updates, request} = prepare(t);
  request(0);
  await nextTurn();
  workers[0].respond();
  assert.equal(request(0), updates[0]);
  request(1);
  await nextTurn();
  assert.equal(request(1, {mode: "arrival"}), null);
  assert.equal(workers[0].terminated, true);
  assert.equal(canvas.width, 0);
  workers[0].respond();
  assert.equal(updates.length, 1);
  await nextTurn();
  assert.equal(workers[1].sent[1].mode, "arrival");

  assert.equal(request(1, {mode: "arrival", parameters: {pace: 2, unlisted: 99}}), null);
  await nextTurn();
  assert.equal(workers[1].terminated, true);
  assert.deepEqual(workers[2].sent[0].parameters, {pace: 2});
  assert.equal(request(1, {mode: "arrival", parameters: {pace: 2}, scale: "auto"}), null);
  await nextTurn();
  assert.equal(workers[2].terminated, true);
  assert.equal(request(1, {mode: "arrival", parameters: {pace: 2}, scale: "auto", context: {}}), null);
  await nextTurn();
  assert.equal(workers[3].terminated, true);
  workers[4].respond();
  assert.equal(updates[1].revision, 2);
  client.clear();
  assert.equal(workers[4].terminated, true);
  workers[4].respond();
  assert.equal(updates.length, 2);
});

test("timeouts and invalid replies free the sandbox and can recover on a new selection", async t => {
  const {client, workers, updates, request} = prepare(t, {timeoutMs: 10});
  request(0);
  await nextTurn();
  await nextTurn(20);
  assert.match(client.error.message, /超时/);
  assert.equal(workers[0].terminated, true);
  assert.deepEqual(updates, [null]);
  workers[0].respond();
  assert.equal(request(1), null);
  await nextTurn();
  assert.equal(workers.length, 1);
  request(1, {mode: "arrival"});
  await nextTurn();
  workers[1].onmessage({data: {id: workers[1].sent[1].id, values: new Float64Array(1)}});
  assert.match(client.error.message, /无效/);
  assert.equal(workers[1].terminated, true);
  request(1, {context: {}});
  await nextTurn();
  workers[2].respond();
  assert.equal(client.error, undefined);
  assert.equal(updates.at(-1).key, "1");
});

const observationFor = (robotId, generation = 1) => ({robot_id: robotId, generation, ball: {range: 2}});
const seatSample = (robotId, t, team = 1, generation = 1) => ({
  robot_id: robotId, team, t, generation, observation: observationFor(robotId, generation),
  telemetry: {"play/score": {type: "scalar", value: 7}},
  other: {observation: observationFor("other")}, profiles: {red: "private"},
});
const marker = {type: "marker", value: {point: [1, 2], label: "球"}};

test("a private layer receives only its channel and resets across seats and permissions", async t => {
  const {workers, updates, request} = prepare(t);
  request(0);
  await nextTurn();
  workers[0].respond();
  const blue = seatSample("blue", 0);
  assert.equal(request(0, {mode: "perceived", seat: blue}), null);
  assert.equal(workers[0].terminated, true);
  await nextTurn();
  const [init, first] = workers[1].sent;
  assert.deepEqual(init, {source: plugin.source, parameters: {pace: 1}});
  assert.deepEqual(first.input, {field, robot_id: "blue", team: 1, generation: 1, t: 0,
    observation: observationFor("blue")});
  assert.equal(first.output, "draw");
  assert.equal(first.cols, undefined);
  workers[1].draw([marker]);
  assert.deepEqual(updates.at(-1).frame, {t: 0});
  assert.deepEqual(updates.at(-1).entries, [marker]);
  assert.equal(updates.at(-1).input, undefined);

  request(1, {mode: "perceived", seat: seatSample("blue", 1)});
  await nextTurn();
  const red = seatSample("red", 1, 2);
  assert.equal(request(1, {mode: "perceived", seat: red}), null);
  assert.equal(workers[1].terminated, true);
  workers[1].draw([marker]); // Old private result cannot return after a seat switch.
  assert.equal(updates.length, 2);
  await nextTurn();
  assert.equal(workers[2].sent[1].side, 2);
  assert.equal(workers[2].sent[1].input.robot_id, "red");
  assert.equal(request(1, {mode: "perceived"}), null);
  assert.equal(workers[2].terminated, true);
  workers[2].draw([marker]);
  assert.equal(updates.length, 2);

  assert.equal(request(1, {mode: "perceived", seat: {...red, observation: blue.observation}}), null);
  assert.equal(request(1, {mode: "perceived", seat: seatSample("red", 1, 2, 2)}), null);
  await nextTurn();
  assert.equal(workers.length, 3);
  assert.equal(request(1, {mode: "decision", seat: red}), null);
  await nextTurn();
  assert.deepEqual(workers[3].sent[1].input, {field, robot_id: "red", team: 2, generation: 1, t: 1,
    telemetry: red.telemetry});
  workers[3].draw([marker]);
  assert.equal(request(2, {mode: "decision", seat: {...red, telemetry: null}}), null);
  assert.equal(workers[3].terminated, true);
});

test("draw output uses Debug Draw geometry and clears an empty or expired frame", async t => {
  const {client, workers, updates, request} = prepare(t);
  const options = {mode: "decision", seat: seatSample("blue", 2)};
  const entries = [marker,
    {type: "arrow", value: [[0, 0], [1, 2]]},
    {type: "trajectory", value: [[0, 0], [1, 1], [1, 2]]},
    {type: "heatmap", value: {width: 2, height: 1, values: [1, -1]}},
    {type: "vector_field", value: {width: 2, height: 1, values: [[1, 0], [0, 1]]}},
  ];
  request(2, options);
  await nextTurn();
  workers[0].draw([...entries, {type: "scalar", value: 3}, {type: "marker", value: {point: [1, 1001]}},
    {type: "heatmap", value: {width: 2, height: 1, values: [1]}}, null]);
  assert.deepEqual(updates.at(-1).entries, entries);
  assert.equal(updates.at(-1).reason, "");
  assert.equal(updates.at(-1).canvas, undefined);

  request(3, {...options, seat: seatSample("blue", 3)});
  await nextTurn();
  workers[0].draw([]);
  assert.deepEqual(updates.at(-1).entries, []);
  assert.match(updates.at(-1).reason, /没有可绘制图形/);
  assert.equal(request(2, options), null); // A seek back cannot borrow a future surface.
  assert.equal(workers[0].terminated, true);
  await nextTurn();
  const {id} = workers[1].sent[1];
  workers[1].onmessage({data: {id, reason: "无可见目标"}});
  assert.equal(updates.at(-1).reason, "无可见目标");
  request(3, {...options, seat: seatSample("blue", 3)});
  await nextTurn();
  workers[1].draw(new Array(MAX_DRAW_ENTRIES + 1).fill(marker));
  assert.match(client.error.message, /过多/);
  assert.equal(workers[1].terminated, true);
  assert.equal(updates.at(-1), null);
});

test("heatmaps can use private samples and geometry can use match inputs", async t => {
  const {workers, updates, request} = prepare(t);
  request(9, {mode: "confidence", seat: seatSample("red", 8.9, 2)});
  await nextTurn();
  workers[0].respond();
  const heat = updates[0];
  assert.equal(heat.side, 2);
  assert.deepEqual(heat.frame, {t: 8.9});
  assert.equal(heat.sample(0, 0), 3);
  assert.equal(heat.input, undefined);
  request(9, {mode: "overview"});
  await nextTurn();
  assert.equal(workers[0].terminated, true);
  assert.deepEqual(workers[1].sent[0].profiles, plugin.profiles);
  assert.deepEqual(workers[1].sent[1].input.frame.ball, [0, 2]);
  workers[1].draw([marker]);
  assert.deepEqual(updates[1].frame, {t: 9});
  assert.deepEqual(updates[1].entries, [marker]);
});

function runWorker(source, job, init = {}) {
  const messages = [];
  const port = {postMessage: value => messages.push(value)};
  const sandbox = {
    TextEncoder, MessageEvent,
    Blob: class { constructor([source]) { this.source = source; } },
    URL: {createObjectURL: blob => blob, revokeObjectURL() {}},
    importScripts: blob => runInNewContext(blob.source, sandbox),
  };
  sandbox.self = sandbox;
  runInNewContext(WORKER_SCRIPT, sandbox);
  sandbox.onmessage({ports: [port]});
  port.onmessage(new MessageEvent("message", {data: {source, parameters: {}, ...init}}));
  port.onmessage(new MessageEvent("message", {data: job}));
  return messages;
}

test("worker calls draw without profiles, bounds replies and keeps the legacy heatmap protocol", () => {
  const job = {id: 1, input: {field}, side: 1, mode: "test", output: "draw"};
  const [drawing] = runWorker(`self.createModel = function(input, side, parameters) {
    if (arguments.length !== 3) throw Error();
    return {draw(mode) {
      const circular = {}; circular.self = circular;
      return [{type: "marker", value: {point: [1, 2], label: "很大".repeat(60000)}},
        {type: "marker", value: circular},
        ...Array.from({length: 99}, () => ({type: "marker", value: {point: [1, 2], label: mode}}))];
    }};
  }`, job);
  assert.equal(drawing.id, 1);
  assert.ok(new TextEncoder().encode(drawing.draw).byteLength <= MAX_DRAW_BYTES);
  const shapes = JSON.parse(drawing.draw);
  assert.equal(shapes.length, MAX_DRAW_ENTRIES - 2);
  assert.deepEqual(shapes[0], {type: "marker", value: {point: [1, 2], label: "test"}});
  const [heat] = runWorker(`self.createModel = function(input, side, parameters, profiles) {
    return {reason() { return ""; }, value(mode, x, y) { return profiles.offset + x + y; }};
  }`, {...job, output: undefined, cols: 2, rows: 1}, {profiles: {offset: 4}});
  assert.deepEqual(Array.from(heat.values), [0, 8]);
});
