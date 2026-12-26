import assert from "node:assert/strict";
import test from "node:test";
import { cameraSmoothingAlpha } from "../timeline.js";

test("camera smoothing respects frame time and avoids jumps after a stalled frame", () => {
  const alpha = cameraSmoothingAlpha(16, 85);
  assert.ok(alpha > 0 && alpha < 1);
  // Ordinary elapsed frames compose to the same result at different FPS.
  assert.ok(Math.abs(1 - (1 - alpha) ** 2 - cameraSmoothingAlpha(32, 85)) < 1e-12);
  assert.equal(cameraSmoothingAlpha(5000, 85), cameraSmoothingAlpha(100, 85));
  assert.equal(cameraSmoothingAlpha(0, 85), 0);
  assert.equal(cameraSmoothingAlpha(16, 85, true), 1);
});
