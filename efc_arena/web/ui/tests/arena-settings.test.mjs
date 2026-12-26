import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";

const three = new URL("../../match/vendor/three/build/three.module.js", import.meta.url).href;
const hooks = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier === "/vendor/three/three.module.js" ? three : specifier, context);
  },
});
const { Arena, ArenaModels } = await import("../arena.js");
const { Scene } = await import(three);
hooks.deregister();

test("a delayed rig uses the finish selected while it was loading", async () => {
  const settings = { quality: "full", shadows: true, finish: "silver" };
  const arena = new Arena(null, () => {}, settings);
  const world = new Scene();
  const ground = {};
  const models = new ArenaModels(world, ground);
  let resolveRig;
  Object.assign(arena, {
    abort: new AbortController(), config: {}, renderer: { shadowMap: {} }, world, ground, models,
    loadRigs: () => new Promise(resolve => { resolveRig = resolve; }),
  });

  const loading = arena.configure();
  settings.finish = "pearl";
  assert.equal(arena.configure(), loading);

  const parts = [{
    name: "base", parent: -1, pos: [0, 0, 0], quat: [1, 0, 0, 0], axis: [0, 0, 1],
    primitive: {kind: "sphere", size: [.1, 0, 0], pos: [0, 0, 0], quat: [1, 0, 0, 0]},
    material: {rgba: [.5, .5, .5, 1]},
    alternate_material: {rgba: [.8, .8, .8, 1]},
  }];
  resolveRig([{ id: "test", roster: [["robot", 1]], parts }]);
  await loading;

  assert.equal(models.finish, "pearl");
  const [{ batches: [mesh] }] = [...models.rig.values()];
  assert.equal(mesh.material.color.r, .8);
});
