import assert from "node:assert/strict";
import test from "node:test";
import {gzipSync} from "node:zlib";
import {replayRigReader, replayTextureUrl, rigTexture, rigUrl} from "../robot-rig.js";

test("offline mixed and implicit recordings only load their own assets", async t => {
  const fetch = globalThis.fetch;
  globalThis.fetch = () => { throw Error("unexpected network request"); };
  t.after(() => { globalThis.fetch = fetch; });
  const packed = data => gzipSync(JSON.stringify(data)).toString("base64");
  const archive = {rig_assets: {local: packed(["local"])}};
  const assets = {rigs: {published: packed(["published"])}};
  const read = replayRigReader(archive, assets);
  assert.deepEqual(await (await read(rigUrl("local", "full"))).json(), ["local"]);
  assert.deepEqual(await (await read(rigUrl("published", "full"))).json(), ["published"]);
  assert.equal((await read(rigUrl("unknown", "full"))).status, 404);
  const legacy = replayRigReader({}, {rig: packed(["legacy"])});
  assert.deepEqual(await (await legacy(rigUrl(null, "full", true))).json(), ["legacy"]);
});

test("uploaded archives can fall back to a published rig when the active scene lacks it", async t => {
  const fetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async url => {
    calls.push(url);
    return new Response(null, {status: url.startsWith("/rigs/") ? 404 : 200});
  };
  t.after(() => { globalThis.fetch = fetch; });
  const read = replayRigReader({}, null);
  assert.equal((await read(rigUrl("published", "full"))).status, 200);
  assert.deepEqual(calls, ["/rigs/published/full.json", "/replay-rigs/published/full.json"]);
});

test("untrusted geometry can only refer to its rig's published textures", () => {
  const valid = "/rig-textures/published/visor.png";
  assert.equal(rigTexture(valid, "published"), valid);
  assert.equal(rigTexture(valid, "other"), null);
  assert.equal(rigTexture("/rig-textures/published/../secret.png", "published"), null);
  assert.equal(rigTexture("https://invalid.example/visor.png", "published"), null);
  assert.equal(rigUrl("../unrelated", "full"), null);
});

test("recorded T2 material presets retain the team kit and only known historical maps", async () => {
  const parts = [
    {name: "head_pitch_link", role: "head", surface: "head", kit: "visor",
      texture: "/t2/head.png", orm: "/t2/head_orm.png"},
    {name: "left_shoulder_pitch_link", surface: "kit", kit: "kit", club: "primary"},
    {name: "unrecognized", surface: "__proto__", kit: "__proto__", texture: "/t2/private.png"},
  ];
  const read = replayRigReader({rig_assets: {t2: gzipSync(JSON.stringify(parts)).toString("base64")}});
  const [head, shoulder, unknown] = await (await read(rigUrl("t2", "full"))).json();
  assert.equal(rigTexture(head.material.texture, "t2"), "/rig-textures/t2/head.png");
  assert.equal(rigTexture(head.material.orm, "t2"), "/rig-textures/t2/head_orm.png");
  assert.deepEqual(head.alternate_material.rgba, [.022, .052, .087, 1]);
  assert.equal(shoulder.material.team_color, true);
  assert.equal(shoulder.alternate_material.team_color, true);
  assert.equal(rigTexture(unknown.material.texture, "t2"), null);
  assert.equal(unknown.alternate_material, undefined);
});

test("uploaded replay textures resolve locally, and never substitute arbitrary URLs", () => {
  const path = "/rig-textures/authored-example/head.png";
  const png = "iVBORw0KGgoAAAANSUhEUg==";
  const archive = {rig_textures: {[path]: png, "/arena.png": png}};
  assert.equal(replayTextureUrl(path, archive), `data:${"image/png"};base64,${png}`);
  assert.equal(replayTextureUrl("/arena.png", archive), "/arena.png");
  assert.equal(replayTextureUrl(path, {rig_textures: {[path]: "https://invalid.example/a.png"}}), path);
});
