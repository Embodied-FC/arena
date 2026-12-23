import assert from "node:assert/strict";
import test from "node:test";
import { Frustum, Matrix4, PerspectiveCamera, Vector3 } from "../../match/vendor/three/build/three.core.js";
import { clipGroundToFrustum, drawOcclusions } from "../radar.js";
import { linkShadow } from "../timeline.js";

function inside([x, y], polygon) {
  let result = false;
  for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
    const [ax, ay] = polygon[i], [bx, by] = polygon[j];
    if ((ay > y) !== (by > y) && x < ax + (bx - ax) * (y - ay) / (by - ay)) result = !result;
  }
  return result;
}

test("lens projections stay behind the blocker and end behind a low fallen link", () => {
  const eye = { x: 0, y: 0, z: 1 };
  const box = (lo, hi) => Array.from({ length: 8 }, (_, i) =>
    ({ x: i & 1 ? 1.1 : 1, y: i & 2 ? .1 : -.1, z: i & 4 ? hi : lo }));
  const shadow = linkShadow(eye, box(0, .5), 52);
  assert.ok(inside([1.8, 0], shadow));
  assert.ok(!inside([.95, 0], shadow) && !inside([2.3, 0], shadow));
  assert.deepEqual(linkShadow(eye, box(1, 1.3), 52), []);
  const tilted = [[-.4,.8], [.4,1.2], [-.3,.6], [.5,1]].flatMap(([y,z]) =>
    [1, 1.1].map(x => ({ x, y, z })));
  const long = linkShadow(eye, tilted, 52);
  assert.ok(inside([10, -.25], long));
  assert.ok(long.flat().every(Number.isFinite));
});

test("overlapping links share one clipped nonzero fill", () => {
  const steps = [];
  const ctx = new Proxy({}, { get: (_, key) => (...args) => steps.push([key, ...args]) });
  const triangle = [[1, 0], [2, -1], [2, 1]];
  drawOcclusions(ctx, triangle, [triangle, triangle], (x, y) => [x, y]);
  assert.deepEqual(steps.filter(([op]) => ["clip", "fill", "restore"].includes(op)),
    [["clip"], ["fill"], ["restore"]]);
});

test("follow-view mask matches ground rays when both polygons extend behind the camera", () => {
  const camera = new PerspectiveCamera(42, 1.9, .035, 240);
  const pitch = 36 * Math.PI / 180, distance = 8.2;
  const target = new Vector3(-6, 5.1, .56);
  camera.up.set(0, 0, 1);
  camera.position.copy(target).add(new Vector3(0, -distance * Math.cos(pitch), distance * Math.sin(pitch)));
  camera.lookAt(target);
  camera.updateMatrixWorld();
  const frustum = new Frustum().setFromProjectionMatrix(
    new Matrix4().multiplyMatrices(camera.projectionMatrix, camera.matrixWorldInverse));
  const field = [[-11, -7], [11, -7], [11, 7], [-11, 7]];
  const sight = [[-6.7, 4.5], [-5.7, 4.5], [5, -7], [-11, -7]];
  const project = ([x, y]) => new Vector3(x, y, 0).project(camera).toArray().slice(0, 2);
  for (const points of [field, sight]) {
    assert.ok(points.some(([x, y]) => new Vector3(x, y, 0).applyMatrix4(camera.matrixWorldInverse).z > 0));
  }
  const [outer, hole] = [field, sight].map(points => clipGroundToFrustum(points, frustum.planes).map(project));
  for (const polygon of [outer, hole]) {
    assert.ok(polygon.length >= 3);
    assert.ok(polygon.flat().every(x => Number.isFinite(x) && Math.abs(x) <= 1 + 1e-9));
  }
  const categories = new Set();
  for (let x = -.95; x < 1; x += .1) {
    for (let y = -.95; y < 1; y += .1) {
      const dir = new Vector3(x, y, .5).unproject(camera).sub(camera.position);
      const ground = camera.position.clone().addScaledVector(dir, -camera.position.z / dir.z).toArray();
      const onField = inside(ground, field), visible = inside(ground, sight);
      categories.add(onField ? (visible ? "visible" : "masked") : "off field");
      assert.equal(inside([x, y], outer) !== inside([x, y], hole), onField && !visible, `NDC ${x}, ${y}`);
    }
  }
  assert.equal(categories.size, 3);
});
