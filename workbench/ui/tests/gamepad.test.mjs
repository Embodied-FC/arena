import assert from "node:assert/strict";
import test from "node:test";
import { GamepadInput, dribbleParams, kickTarget, moveHead, readStick, shotSpeed, walkParams } from "../gamepad.js";
import { renderSize, zoomByWheel, zoomFollowWeight } from "../scene.js";
import { cameraSmoothingAlpha } from "../timeline.js";

const pad = ({ x = 0, y = 0, rx = 0, ry = 0, buttons = [], lt = 0, rt = 0 } = {}) => ({
  axes: [x, y, rx, ry],
  buttons: Array.from({ length: 16 }, (_, i) => ({
    pressed: buttons.includes(i) || (i === 7 && rt > 0.5) || (i === 6 && lt > 0.5),
    value: i === 7 ? rt : i === 6 ? lt : Number(buttons.includes(i)),
  })),
});
const input = () => {
  const controls = new GamepadInput();
  controls.sample(pad(), 0);
  return controls;
};

test("camera-relative sticks, dead zone and trigger swap apply to the same sample", () => {
  const controls = input();
  const options = { rotation: -Math.PI / 2, deadzone: .3, swap: true };
  const frame = controls.sample(pad({ x: .28, ry: -1, lt: 1 }), options);
  assert.equal(frame.left.power, 0);
  assert.equal(frame.right.heading, 0);
  assert.equal(frame.shooting, true);
  assert.equal(frame.dribbling, false);
  assert.equal(controls.sample(pad({ rt: .5 }), options).dribbling, true);
});

test("movement stick gives finer low-speed control while shot stick stays linear", () => {
  const controls = input();
  // With the default 18% radial dead zone, .385 is one quarter travel.
  const frame = controls.sample(pad({ x: .385, rx: .385 }));
  assert.ok(Math.abs(frame.left.power - .15625) < 1e-12);
  assert.ok(Math.abs(frame.right.power - .25) < 1e-12);
  assert.ok(Math.abs(controls.sample(pad({ x: .59 })).left.power - .5) < 1e-12);
  assert.equal(controls.sample(pad({ x: 1 })).left.power, 1);
  assert.equal(controls.sample(pad({ x: .18 })).left.power, 0);
});

test("camera smoothing respects frame time and avoids jumps after a stalled frame", () => {
  const alpha = cameraSmoothingAlpha(16, 85);
  assert.ok(alpha > 0 && alpha < 1);
  // Ordinary elapsed frames compose to the same result at different FPS.
  assert.ok(Math.abs(1 - (1 - alpha) ** 2 - cameraSmoothingAlpha(32, 85)) < 1e-12);
  assert.equal(cameraSmoothingAlpha(5000, 85), cameraSmoothingAlpha(100, 85));
  assert.equal(cameraSmoothingAlpha(0, 85), 0);
  assert.equal(cameraSmoothingAlpha(16, 85, true), 1);
});

test("sticks follow field axes and use direction-preserving signed velocity limits", () => {
  assert.equal(readStick(pad({ x: 0.1, y: 0.1 })).power, 0);
  assert.equal(readStick(pad({ y: -1 })).heading, Math.PI / 2);
  assert.equal(readStick(pad({ x: 1, y: 1 })).power, 1);
  const forward = readStick(pad({ x: 1 })), neutral = readStick(pad());
  const leftward = readStick(pad({ ry: -1 }), 2);
  const walk = walkParams(forward, neutral, Math.PI / 2);
  assert.ok(Math.abs(walk.vx) < 1e-8);
  assert.equal(walk.vy, -1);
  assert.equal(walk.vtheta, -2);
  assert.deepEqual(walkParams(forward, leftward, 0), { vx: 3, vy: 0, vtheta: 2 });
  assert.deepEqual(walkParams(neutral, leftward, 0), { vx: 0, vy: 0, vtheta: 2 });
  assert.ok(Math.abs(walkParams(forward, neutral, Math.PI).vx + 1.5) < 1e-8);
  assert.equal(walkParams(neutral, leftward, Math.PI / 2).vtheta, 0);
  const half = { heading: Math.PI / 2, power: 0.5 };
  assert.equal(walkParams({ ...forward, power: 0.5 }, half, 0, { vx: [-1, 2], vtheta: [-1, 3] }).vx, 1);
  assert.equal(walkParams(neutral, half, 0, { vtheta: [-1, 3] }).vtheta, 1.5);
  const diagonal = walkParams(readStick(pad({ x: 1, y: -1 })), neutral, 0);
  assert.ok(Math.abs(diagonal.vx - diagonal.vy) < 1e-8);
  assert.equal(diagonal.vy, 1);
  const rounded = walkParams({ heading: 0.3225, power: 1 }, neutral, 0, { vx: [-1.3, 2.1], vy: [-0.9, 0.7] });
  assert.ok(rounded.vx <= 2.1 && rounded.vy <= 0.7);
});

test("left stick turns toward movement unless the right stick supplies a heading", () => {
  const left = readStick(pad({ y: -1 }));
  const centered = readStick(pad({ rx: 0.1 }), 2);
  const half = { ...left, power: 0.5 };
  const limits = { vtheta: [-1, 3] };
  const auto = walkParams(half, centered, 0, limits);
  assert.equal(auto.vy, 0.5);
  assert.equal(auto.vtheta, 1.5);
  assert.equal(walkParams(left, centered, Math.PI / 2, limits).vtheta, 0);
  const aimed = walkParams(half, readStick(pad({ rx: 1 }), 2), 0, limits);
  assert.deepEqual(aimed, { ...auto, vtheta: 0 });
  const opposite = walkParams(half, readStick(pad({ ry: 1 }), 2), 0, limits);
  assert.deepEqual(opposite, { ...auto, vtheta: -1 });
  assert.deepEqual(walkParams(centered, centered, 0, limits), { vx: 0, vy: 0, vtheta: 0 });
});

test("entry and reconnect require neutral, interruption does not resume held movement", () => {
  const controls = new GamepadInput();
  const pushed = pad({ x: 1, rx: 1 });
  assert.equal(controls.sample(pushed, 10), null);
  assert.equal(controls.sample(pad({ buttons: [0] }), 20), null);
  controls.sample(pad(), 30);
  assert.equal(controls.sample(pushed, 40).driving, true);
  controls.interrupt();
  assert.equal(controls.sample(pushed, 50).driving, false);
  assert.equal(controls.sample(pad({ rx: 1 }), 60).driving, false);
  assert.equal(controls.sample(pad(), 70).driving, true);
  controls.reset();
  assert.equal(controls.sample(pad({ buttons: [12] }), 80), null);
  assert.equal(controls.sample(pad({ rx: 1 }), 90), null);
});

test("D-pad moves head relative to the measured pose, preserving and bounding both axes", () => {
  const controls = input();
  const leftUp = controls.sample(pad({ buttons: [12, 14] }), 20).head;
  assert.deepEqual(leftUp, { yaw: 1, pitch: -1 });
  const target = moveHead(null, { head_yaw: 0.25, head_pitch: 0.1 }, leftUp, 0.1);
  assert.equal(target.head_yaw, 0.375);
  assert.ok(Math.abs(target.head_pitch - 0.028) < 1e-8);
  const rightDown = controls.sample(pad({ buttons: [13, 15] }), 40).head;
  assert.deepEqual(moveHead(target, {}, rightDown, 10), { head_yaw: -1.13, head_pitch: 0.43 });
});

test("wheel zoom is reversible within a bounded range", () => {
  const near = zoomByWheel(1, -3, 1);
  assert.ok(near > 1);
  assert.ok(Math.abs(zoomByWheel(near, 48, 0) - 1) < 1e-8);
  assert.equal(zoomByWheel(2.2, -1000, 0), 2.35);
  assert.equal(zoomByWheel(0.8, 1000, 0), 0.72);
  assert.equal(zoomFollowWeight(1), 0);
  assert.ok(zoomFollowWeight(1.001) < 0.01);
  assert.equal(zoomFollowWeight(1.36), 1);
});

test("render backing scales with wheel zoom until the pixel budget is reached", () => {
  const normal = renderSize(400, 1.65, 1, 1.2, 2);
  const near = renderSize(400, 1.65, 2, 1.2, 2);
  assert.equal(near.height - 32, (normal.height - 32) * 2);
  assert.equal(near.width, normal.width * 2);
  const capped = renderSize(1600, 2.6, 2.35, 1.2, 2);
  assert.ok(capped.width * capped.height * 4 <= 16_000_000);
  assert.ok(capped.width * 2 <= 6144);
});

test("pass, through and chase fire once; RT selects shooting and the right stick sets power", () => {
  const controls = input();
  for (const [index, action] of [[0, "pass"], [3, "through"], [5, "chase"]]) {
    assert.equal(controls.sample(pad({ buttons: [index] }), 10).action, action);
    assert.equal(controls.sample(pad({ buttons: [index] }), 20).action, null);
    controls.sample(pad(), 30);
  }
  assert.equal(controls.sample(pad({ buttons: [1] })).shooting, false);
  assert.equal(controls.sample(pad({ rt: 0.03 })).shooting, false);
  const half = controls.sample(pad({ rt: 0.08, x: 1, ry: -0.59, buttons: [0] }));
  assert.equal(half.shooting, true);
  assert.equal(half.action, null);
  assert.ok(Math.abs(shotSpeed(half.right.power) - 5) < 1e-12);
  assert.equal(half.right.heading, Math.PI / 2);
  assert.deepEqual(controls.sample(pad({ rt: 1, ry: -0.59 })).right, half.right);
  assert.equal(shotSpeed(controls.sample(pad({ rt: 0.08, rx: 1 })).right.power), 9);
  const shooting = pad({ rt: 1 });
  const centered = controls.sample(shooting);
  assert.equal(centered.shooting, true);
  assert.equal(shotSpeed(centered.right.power), 1);
  assert.equal(controls.sample(pad()).shooting, false);
  controls.sample(shooting);
  controls.interrupt();
  assert.equal(controls.sample(shooting).shooting, false);
  controls.sample(pad());
  assert.equal(controls.sample(shooting).shooting, true);
  controls.reset();
  assert.equal(controls.sample(shooting), null);
});

test("LT selects dribbling; left stick specifies direction, speed and STOP", () => {
  const controls = input();
  assert.equal(controls.sample(pad({ lt: 0.03 })).dribbling, false);
  const half = controls.sample(pad({ lt: 0.08, y: -0.59, rx: 1 }));
  assert.equal(half.dribbling, true);
  assert.equal(half.shooting, false);
  const params = dribbleParams(half.left, 0.2);
  assert.equal(params.heading_world, Math.PI / 2);
  assert.ok(Math.abs(params.speed - 1.25) < 1e-12);
  assert.equal(params.stop, false);
  const full = dribbleParams(controls.sample(pad({ lt: 1, x: 1 })).left, 0.2);
  assert.deepEqual({ ...full, heading_world: Math.abs(full.heading_world) },
    { heading_world: 0, speed: 2.5, stop: false });
  const neutral = controls.sample(pad({ lt: 1 }));
  assert.equal(neutral.dribbling, true);
  assert.deepEqual(dribbleParams(neutral.left, 0.2), { heading_world: 0.2, speed: 0, stop: true });
  const digital = pad();
  digital.buttons[6] = { pressed: true };
  assert.equal(controls.sample(digital).dribbling, true);
});

test("both triggers must start neutral and re-arm independently after an interruption", () => {
  const controls = new GamepadInput();
  assert.equal(controls.sample(pad({ lt: 1 })), null);
  assert.equal(controls.sample(pad({ rt: 1 })), null);
  assert.equal(controls.sample(pad()), null);
  assert.equal(controls.sample(pad({ lt: 1 })).dribbling, true);
  controls.interrupt();
  assert.equal(controls.sample(pad({ lt: 1, rt: 1 })).dribbling, false);
  assert.equal(controls.sample(pad({ lt: 1, rt: 1 })).shooting, false);
  controls.sample(pad({ lt: 1 }));
  const shot = controls.sample(pad({ lt: 1, rt: 1 }));
  assert.equal(shot.shooting, true);
  assert.equal(shot.dribbling, false);
  controls.sample(pad({ rt: 1 }));
  assert.equal(controls.sample(pad({ lt: 1, rt: 1 })).dribbling, true);
});

test("passes ignore hidden teammates and opponents; a neutral shot aims at the opposing goal", () => {
  const obs = {
    seat: "blue_1", self: { yaw: 0 },
    players: [
      { seat: "red_1", team_id: 2, visible: true, x: 3, y: 0 },
      { seat: "blue_2", team_id: 1, visible: false, x: 3, y: 0 },
      { seat: "blue_3", team_id: 1, visible: true, x: 3, y: 1 },
    ],
  };
  const ball = { x: 1, y: 0 }, field = { half_length: 11, half_width: 7 };
  const stick = { heading: null };
  const pass = kickTarget("pass", stick, null, obs, ball, field, 1);
  const through = kickTarget("through", stick, null, obs, ball, field, 1);
  assert.equal(pass.heading, Math.atan2(1, 2));
  assert.equal(kickTarget("pass", stick, null, obs, ball, field, 1, false).heading, 0);
  assert.equal(through.heading, Math.atan2(1, 3));
  assert.ok(through.speed > pass.speed);
  assert.equal(kickTarget("shot", stick, 0, obs, ball, field, 1).heading, 0);
  assert.equal(Math.abs(kickTarget("shot", stick, 0, obs, ball, field, 2).heading), Math.PI);
  assert.equal(kickTarget("shot", { heading: -0.6 }, 0, obs, ball, field, 1).heading, -0.6);
});
