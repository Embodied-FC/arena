import assert from "node:assert/strict";
import test from "node:test";
import { parentOriginAllowed, pickRobot, playtestMode, readStudioCursor, robotDecision } from "../../match/playtest.js";

test("Studio distinguishes live, historical poses and explicitly untimed records", () => {
  assert.deepEqual(readStudioCursor({ mode: "live", simTime: 123 }), { mode: "live" });
  assert.deepEqual(readStudioCursor({ mode: "history", simTime: null }), { mode: "history", simTime: null });
  assert.deepEqual(readStudioCursor({ mode: "history", simTime: 0, generation: 2 }),
    { mode: "history", simTime: 0, generation: 2 });
  for (const invalid of [{}, { mode: "playing" }, { mode: "history" }, { mode: "history", simTime: "0" },
    { mode: "history", simTime: null, generation: 2 },
    { mode: "history", simTime: -1 }, { mode: "history", simTime: Infinity },
    { mode: "history", simTime: 0, generation: -1 }, { mode: "history", simTime: 0, generation: 1.5 }]) {
    assert.equal(readStudioCursor(invalid), null);
  }
});

test("Playtest only mounts for an explicit local watch URL", () => {
  const active = value => playtestMode(new URL(value));
  assert.equal(active("http://127.0.0.1:1234/watch?studio=1&embed=1"), true);
  for (const url of ["http://127.0.0.1/watch", "http://127.0.0.1/referee?studio=1",
    "https://arena.example/watch?studio=1", "http://127.0.0.1.arena.example/watch?studio=1"]) {
    assert.equal(active(url), false);
  }
  assert.equal(parentOriginAllowed("vscode-webview://example-id", "http://127.0.0.1:1234"), true);
  assert.equal(parentOriginAllowed("https://studio-id.vscode-webview.net", "http://127.0.0.1:1234"), true);
  assert.equal(parentOriginAllowed("https://vscode-webview.net.arena.example", "http://127.0.0.1:1234"), false);
});

test("the latest sampled decision and the previously applied skill keep independent timestamps", () => {
  const frame = { observation: { robot_id: "blue_1", generation: 7, sim_time_s: 14.98 },
    executing: { skill: "walk", params: { target: [100, 100] } } };
  const inspected = { generation: 7, sim_time_s: 15, playtest_clock: { mode: "paused" },
    inspection: { blue_1: { frame, decision: { intent: "pass", receiver: "blue_3", generation: 7,
      sample_time_s: 15, sim_time_s: 15, target: [2.5, 1], estimate: [1.25, -.5], ball_source: "memory" } } } };
  const decision = robotDecision(inspected, "blue_1");
  assert.deepEqual(decision, {
    generation: 7, simTime: 15, intent: "pass", receiver: "blue_3", target: { x: 2.5, y: 1 },
    estimate: { x: 1.25, y: -.5 }, ballSource: "memory", requested: null, executing: "walk",
  });
  // A public snapshot, a generation reset and a stale sample all remove the plan.
  assert.equal(robotDecision({ ...inspected, inspection: undefined }, "blue_1"), null);
  assert.equal(robotDecision({ ...inspected, generation: 8 }, "blue_1"), null);
  assert.equal(robotDecision({ ...inspected, sim_time_s: 16 }, "blue_1"), null);
  delete inspected.inspection.blue_1.frame;
  delete inspected.inspection.blue_1.decision.target;
  const pending = robotDecision(inspected, "blue_1");
  assert.equal(pending.intent, "pass");
  assert.equal(pending.target, null);
  assert.equal(pending.executing, null);
});

test("pitch picking finds the nearest visible body or shirt number", () => {
  const markers = new Map([
    ["blue_1", { foot: { x: 40, y: 60 }, head: { x: 44, y: 20 }, label: { x: 55, y: 10 } }],
    ["red_2", { foot: { x: 52, y: 68 }, head: { x: 53, y: 40 } }],
    ["blue_3", { foot: { x: 70, y: 68, behind: true }, head: { x: 70, y: 35, behind: true } }],
  ]);
  assert.equal(pickRobot(markers, 42, 40), "blue_1");
  assert.equal(pickRobot(markers, 55, 10), "blue_1");
  assert.equal(pickRobot(markers, 54, 65), "red_2");
  assert.equal(pickRobot(markers, 70, 47), null);
});
