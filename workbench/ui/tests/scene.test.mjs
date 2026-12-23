import assert from "node:assert/strict";
import test from "node:test";
import { frameStudio, fullPitchHeight, projectStudio, PlayerScene } from "../scene.js";

const viewport = { width: 2400, height: 1504, cssWidth: 1200, cssHeight: 752, view: [0, 64, 2400, 1440] };

test("full pitch includes near corners and both crossbars in portrait and landscape", () => {
  for (const [w, h] of [[390, 670], [1440, 778], [844, 270]]) {
    for (const [l, b, d, goal] of [[11, 7, 25.08, 2.6], [1.5, 1.2, 5, 1.2]]) {
      const height = fullPitchHeight(w, h, l, b, d, goal);
      const mapping = frameStudio({ style: {} }, viewport, w, h, height, d);
      for (const side of [-1, 1]) {
        for (const point of [{ x: side * l, y: -b }, { x: side * (l + .65), y: -goal / 2, z: 1.65 }]) {
          const p = projectStudio(mapping, point);
          assert.ok(p.x > 0 && p.x < w && p.y > 0 && p.y < h);
        }
      }
    }
  }
});

test("follow centers the rendered ball and click projection inverts the same frame", () => {
  const ball = { x: -3, y: 1.5, z: .11 };
  const mapping = frameStudio({ style: {} }, viewport, 1080, 720, 1800, 25.08, ball);
  const { x, y } = projectStudio(mapping, ball);
  assert.ok(Math.abs(x - 540) < 1e-9 && Math.abs(y - 360) < 1e-9);
  const hit = PlayerScene.prototype.unproject.call({ mapping, distance: 25.08 }, x, y, ball.z);
  assert.ok(Math.abs(hit.x - ball.x) < 1e-9 && Math.abs(hit.y - ball.y) < 1e-9);
});
