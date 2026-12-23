import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import * as T from "../../match/vendor/three/build/three.module.js";

const three = new URL("../../match/vendor/three/build/three.module.js", import.meta.url).href;
const source = await readFile(new URL("../tactical-turf.js", import.meta.url), "utf8");
const { tacticalGroundPoint } = await import(`data:text/javascript;base64,${Buffer.from(
  source.replace('"/vendor/three/three.module.js"', JSON.stringify(three)),
).toString("base64")}`);

const field = { length: 22, width: 14 };
const bounds = { left: 137, top: 81, width: 816, height: 504 };
const canvas = { getBoundingClientRect: () => bounds };

function clientProjection(camera, p) {
  const q = p.project(camera);
  return [bounds.left + (q.x + 1) / 2 * bounds.width, bounds.top + (1 - q.y) / 2 * bounds.height];
}

for (const yUp of [false, true]) {
  test(`picks the same field metres at an oblique angle (${yUp ? "Y-up" : "Z-up"})`, () => {
    const camera = yUp
      ? new T.OrthographicCamera(-15, 15, 9, -9, .05, 80)
      : new T.PerspectiveCamera(40, bounds.width / bounds.height, .05, 80);
    if (yUp) camera.position.set(3, 19, 17);
    else {
      camera.position.set(3, -17, 19);
      camera.up.set(0, 0, 1);
    }
    camera.lookAt(0, 0, 0);
    camera.updateMatrixWorld();
    const worldPoint = (x, y) => yUp ? new T.Vector3(x, 0, -y) : new T.Vector3(x, y, 0);
    for (const [x, y] of [[-5.7, 3.8], [4.5, -3.1], [0, 0]]) {
      const point = tacticalGroundPoint(canvas, camera, field, ...clientProjection(camera, worldPoint(x, y)), yUp);
      assert.ok(Math.hypot(point.x - x, point.y - y) < 1e-6);
    }
    const beyondTouchline = clientProjection(camera, worldPoint(0, 8.4));
    assert.equal(tacticalGroundPoint(canvas, camera, field, ...beyondTouchline, yUp), null);
    assert.equal(tacticalGroundPoint(canvas, camera, field, 30, 30, yUp), null);
  });
}

test("a ray toward the sky never pins the pitch behind the camera", () => {
  const camera = new T.PerspectiveCamera(40, bounds.width / bounds.height, .05, 80);
  camera.up.set(0, 0, 1);
  camera.position.set(0, -17, 3);
  camera.lookAt(0, 0, 10);
  camera.updateMatrixWorld();
  assert.equal(tacticalGroundPoint(canvas, camera, field, bounds.left + bounds.width / 2,
    bounds.top + bounds.height / 2), null);
});
