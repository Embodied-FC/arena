import assert from "node:assert/strict";
import test from "node:test";

globalThis.matchMedia = () => ({ matches: false });
const { presentation } = await import("../presentation.js");

function setup(t) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  globalThis.document = {
    createElement: () => ({ dataset: {}, textContent: "", setAttribute() {} }),
  };
  globalThis.window = { addEventListener() {} };
  let banner;
  const hud = presentation({ append: element => { banner = element; } });
  return { hud, banner };
}

const match = changes => ({
  phase: "play", score: [0, 0], generation: 1, paused: false, can_act: true,
  set_play: "none", set_play_team: null, referee_notices: [], ...changes,
});

test("a fresh decision survives the set play clearing and two identical calls can each appear", t => {
  const { hud, banner } = setup(t);
  const old = { seq: 1, generation: 1, kind: "corner", team: 0 };
  hud.match(match({ referee_notices: [old] }));
  assert.equal(banner.hidden, true, "joining doesn't replay an earlier call");

  const notice = { seq: 2, generation: 2, kind: "throw_in", team: 1, detail: "touch_line" };
  const live = match({ generation: 2, referee_notices: [old, notice] });
  hud.match(live);
  assert.equal(banner.hidden, false);
  assert.equal(banner.dataset.kind, "referee");
  assert.equal(banner.textContent, "界外球 · 红方球权 · 球越过边线");

  t.mock.timers.tick(2600);
  hud.match(live);
  assert.equal(banner.hidden, true, "an unchanged snapshot doesn't repost it");

  const next = { ...notice, seq: 3, generation: 3 };
  hud.match(match({ generation: 3, referee_notices: [old, notice, next] }));
  assert.equal(banner.hidden, false);
  hud.match(match({ generation: 4, referee_notices: [old, notice, next] }));
  assert.equal(banner.hidden, true, "a newer generation dismisses the old call");
  hud.match(live);
  assert.equal(banner.hidden, true, "out-of-order snapshot doesn't bring the call back");
});

test("skipping snapshots and receiving a score with a fresh notice don't lose decisions", t => {
  const { hud, banner } = setup(t);
  hud.match(match());
  const calls = [
    { seq: 1, generation: 2, kind: "throw_in" },
    { seq: 2, generation: 3, kind: "corner", team: 0 },
    { seq: 3, generation: 3, kind: "penalize", team: 1, robot_id: "red_1", detail: "manual" },
  ];
  hud.match(match({ score: [1, 0], generation: 4, referee_notices: calls }));
  assert.match(banner.textContent, /蓝方进球/);
  t.mock.timers.tick(1900);
  assert.equal(banner.textContent, "界外球 / 角球 · 蓝方球权");
  t.mock.timers.tick(2500);
  assert.match(banner.textContent, /红方球员被判罚/);
  t.mock.timers.tick(2500);
  assert.equal(banner.hidden, true);
});
