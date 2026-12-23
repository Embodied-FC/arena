import assert from "node:assert/strict";
import test from "node:test";

test("upgrade the old finish once, keep other preferences and honor later choices", async t => {
  const old = { camera: "follow", quality: "high", deadzone: 26, volume: 23, finish: "pearl" };
  const storage = new Map([["touchline.preferences.v1", JSON.stringify(old)]]);
  const globals = {
    matchMedia: () => ({ matches: false }),
    localStorage: { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value) },
  };
  for (const [key, value] of Object.entries(globals)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, value });
    t.after(() => {
      if (original) Object.defineProperty(globalThis, key, original);
      else delete globalThis[key];
    });
  }

  const { preferences } = await import("../settings.js?upgrade");
  assert.equal(preferences.finish, "silver");
  assert.equal(preferences.cone, true);
  assert.equal(preferences.resolutionScale, 100);
  const migrated = JSON.parse(storage.get("touchline.preferences.v2"));
  for (const [key, value] of Object.entries({ ...old, finish: "silver" })) {
    assert.equal(migrated[key], value);
  }
  storage.set("touchline.preferences.v2", JSON.stringify({
    ...migrated, finish: "pearl", cone: false, resolutionScale: 65, watchCamera: "top", refereeCamera: "free",
  }));
  const reloaded = await import("../settings.js?reload");
  assert.equal(reloaded.preferences.finish, "pearl");
  assert.equal(reloaded.preferences.cone, false);
  assert.equal(reloaded.preferences.resolutionScale, 65);
  assert.equal(reloaded.preferences.watchCamera, "top");
  assert.equal(reloaded.preferences.refereeCamera, "free");
  storage.set("touchline.preferences.v2", JSON.stringify({
    ...migrated, resolutionScale: 500, watchCamera: "unavailable",
  }));
  const invalid = await import("../settings.js?invalid");
  assert.equal(invalid.preferences.resolutionScale, 100);
  assert.equal(invalid.preferences.watchCamera, "auto");
});
