import assert from "node:assert/strict";
import {setTimeout as nextTurn} from "node:timers/promises";
import test from "node:test";
import {createHeatClient} from "../../tactics/client.js";
import {createHeatModel} from "../../tactics/model.js";
import {renderGrid} from "../../tactics/renderer.js";

function input(t) {
  return {
    field: {type: "2025_5v5", length: 16, width: 12, goal_width: 2.5},
    teams: {blue: 1, red: 2},
    frame: {t, generation: 1, ball: [0, 2], players: {
      blue: {pose: [-2, 2, 0], upright: true, can_act: true, decision: {intent: "hold"}},
      red: {pose: [2, -2, Math.PI], upright: true, can_act: true},
    }, motion: "recorded poses"},
  };
}

test("grid peaks in field coordinates agree with point queries; missing input has no pixel data", () => {
  const sample = input(0);
  const model = createHeatModel(sample, 1);
  const {peak, pixels, cols, rows} = renderGrid(model, sample.field, "transition");
  assert.equal(pixels.length, cols * rows * 4);
  assert.ok(Math.abs(peak[0]) < .1 && Math.abs(peak[1] - 2) < .1);
  assert.ok(model.value("transition", ...peak) > .99);
  function alphaAt(x, y) {
    const row = Math.floor((.5 - y / sample.field.width) * rows);
    const col = Math.floor((x / sample.field.length + .5) * cols);
    return pixels[(row * cols + col) * 4 + 3];
  }
  assert.ok(alphaAt(0, 2) > alphaAt(0, -2));
  const empty = createHeatModel({...sample, frame: {...sample.frame, ball: null}}, 1);
  const result = renderGrid(empty, sample.field, "transition");
  assert.equal(result.pixels, null);
  assert.equal(result.peak, null);
  assert.equal(result.reason, "无球位");
});

test("worker client starts only the latest pending frame and invalidates results across layer changes", async t => {
  const canvas = {
    getContext: () => ({
      createImageData: (cols, rows) => ({data: new Uint8ClampedArray(cols * rows * 4)}),
      putImageData() {}, clearRect() {},
    }),
  };
  const original = Object.getOwnPropertyDescriptor(globalThis, "document");
  Object.defineProperty(globalThis, "document", {configurable: true, value: {createElement: () => canvas}});
  const workers = [], updates = [];
  const client = createHeatClient(surface => updates.push(surface), {intervalMs: 0, createWorker() {
    const worker = {
      sent: [],
      postMessage(message) { this.sent.push(message); },
      terminate() { this.terminated = true; },
      respond(message) {
        const {id, input: sample, side, mode} = message;
        this.onmessage({data: {id, grid: renderGrid(createHeatModel(sample, side), sample.field, mode)}});
      },
    };
    workers.push(worker);
    return worker;
  }});
  t.after(() => {
    client.clear();
    if (original) Object.defineProperty(globalThis, "document", original);
    else delete globalThis.document;
  });

  client.render(input(0), 1, "control", {key: 0, context: "room"});
  await nextTurn();
  const worker = workers[0];
  assert.equal(worker.sent.length, 1);
  assert.equal(worker.sent[0].input.frame.motion, undefined);
  assert.equal(worker.sent[0].input.frame.players.blue.decision, undefined);

  client.render(input(1), 1, "control", {key: 1, context: "room"});
  client.render(input(2), 1, "control", {key: 2, context: "room"});
  worker.respond(worker.sent[0]);
  assert.equal(updates[0].frame.t, 0);
  await nextTurn();
  assert.deepEqual(worker.sent.map(job => job.input.frame.t), [0, 2]);
  assert.equal(client.render(input(2), 1, "transition", {key: 2, context: "room"}), null);
  worker.respond(worker.sent[1]);
  assert.equal(updates.length, 1);
  await nextTurn();
  worker.respond(worker.sent[2]);
  assert.equal(updates[1].mode, "transition");
  assert.equal(updates[1].frame.t, 2);
  assert.equal(updates[1].model.value("transition", 0, 2), 1);
  assert.equal(updates[1].revision, 2);

  assert.equal(client.render(input(2), 1, "transition", {key: 2, context: "new room"}), null);
  await nextTurn();
  client.clear();
  assert.equal(worker.terminated, true);
  assert.equal(canvas.width, 0);
  worker.respond(worker.sent[3]);
  assert.equal(updates.length, 2);
  client.render({...input(0), blue_defends: "right"}, 1, "threat", {key: 0, context: "new room"});
  await nextTurn();
  assert.equal(workers.length, 2);
  workers[1].respond(workers[1].sent[0]);
  assert.equal(updates[2].revision, 3);
  assert.equal(workers[1].sent[0].input.blue_defends, "right");
  assert.ok(updates[2].model.value("threat", -7, 0) > updates[2].model.value("threat", 7, 0));
});
