import assert from "node:assert/strict";
import test from "node:test";
import { ballDistance, frameAt, matchEvents, observedObjects, recordedMotion, validateRecording } from "../../match/analysis-field.js";

test("changes inside a pose block survive reverse seeks but never leak to local view or across restarts", () => {
  const pack = n => {
    const q = new Float32Array(n * 83);
    for (let i = 0; i < n; i++) q[i*83+3] = q[i*83+6] = Math.SQRT1_2;
    return Buffer.from(q.buffer).toString("base64");
  };
  const a = {pose:[0,0,0], visible:["b"], gait:{skill:"walk", vx:1, vy:0, vtheta:0}};
  const b = {pose:[1,0,0], gait:{skill:"shoot", heading_world:0, speed:3}};
  const frames = [
    {t:0, generation:1, motion:pack(1), players:{a,b}},
    {t:.1, generation:1, motion:pack(5), players:{a,b},
      gait_updates:[{}, {a:{skill:"hold"}}, {a:b.gait}, {}]},
  ];
  const motion = recordedMotion({robot_ids:["a","b"], dt:.02}, frames);
  assert.equal(motion(0,.08,"a",false).gaits.a.skill, "shoot");
  assert.equal(motion(0,.04,"a",false).gaits.a.skill, "hold");
  assert.deepEqual(Object.keys(motion(0,.08,"a",true).gaits), ["a"]);
  assert.equal(motion(0,.08,"a",true).gaits.a.skill, "walk");
  frames[1].generation++;
  assert.equal(motion(0,.08,"a",false).gaits.a.skill, "walk");
});

test("3D uses control ticks, holds across restarts and masks hidden actors before rendering", () => {
  const pack = (...values) => Buffer.from(new Float32Array(values.flatMap(v =>
    [...Array(38).fill(v), ...Array(38).fill(-v), ...Array(7).fill(v+10)])).buffer).toString("base64");
  const player = {visible: [], sees_ball: false};
  const frames = [
    {t: 0, motion: pack(0), generation: 1, players: {red: player}},
    {t: .1, motion: pack(1,2,3,4,5), generation: 1, players: {red: player}},
    {t: .2, motion: pack(9,10), generation: 2, players: {red: player}},
  ];
  const motion = recordedMotion({robot_ids: ["red","blue"], dt: .02}, frames);
  assert.equal(motion(0, .039, "red", false).poses.blue[0], -1);
  assert.equal(motion(0, .04, "red", false).poses.red[0], 2);
  assert.equal(motion(1, .19, "red", false).ball[0], 15);
  assert.equal(motion(2, .2, "red", false).ball[0], 20);
  const local = motion(0, .08, "red", true);
  assert.deepEqual(Object.keys(local.poses), ["red"]);
  assert.equal(local.poses.red[0], 0);
  assert.equal(local.ball, null);
  player.visible.push("blue");
  player.sees_ball = true;
  assert.equal(motion(1, .15, "red", true).poses.blue[0], -5);
  assert.equal(motion(1, .15, "red", true).ball[0], 15);
});

test("standard local replay uses the exposure geometry while global replay follows physics", () => {
  const rig = (x, w=1, z=0) => [x, 0, 0, w, 0, 0, z];
  const pack = (...poses) => Buffer.from(new Float32Array(poses.flat()).buffer).toString("base64");
  const players = {observer: {
    pose:[0, 0, Math.PI], visible:["seen"], sees_ball:true,
    gait:{skill:"walk", vx:1, vy:0, vtheta:0},
    exposure:{sim_time:0, motion:pack(rig(0), rig(1), rig(2))},
  }};
  const frame = {t:.02, generation:1, players, motion:pack(rig(0, 0, 1), rig(-1), rig(-2), rig(3))};
  const motion = recordedMotion({robot_ids:["observer", "seen", "hidden"], dt:.02,
    pose_widths:{observer:7, seen:7, hidden:7}}, [frame]);
  const local = motion(0, .02, "observer", true);
  assert.deepEqual(Object.keys(local.poses), ["observer", "seen"]);
  assert.equal(local.poses.observer[3], 1);
  assert.equal(local.poses.seen[0], 1);
  assert.equal(local.ball[0], 2);

  const global = motion(0, .02, "observer", false);
  assert.equal(global.poses.observer[6], 1);
  assert.equal(global.poses.seen[0], -1);
  assert.equal(global.poses.hidden[0], -2);
  assert.equal(global.ball[0], 3);
});

test("malformed recorded exposures do not fall back to world truth in local view", () => {
  const pack = (...poses) => Buffer.from(new Float32Array(poses.flat()).buffer).toString("base64");
  const player = {visible:["b"], sees_ball:true, exposure:{motion:pack([1, 2, 3])}};
  const pose = [1, 0, 0, 1, 0, 0, 0];
  const frame = {t:0, generation:1, players:{a:player}, motion:pack(pose, pose, pose)};
  const motion = recordedMotion({robot_ids:["a", "b"], dt:.02, pose_widths:{a:7, b:7}}, [frame]);
  assert.deepEqual(Object.keys(motion(0,0,"a",true).poses), []);
  assert.equal(motion(0,0,"a",true).ball, null);
  assert.equal(motion(0,0,"a",false).ball[0], 1);
});

test("hardware camera uses only its timestamped anonymous detections in each team's field frame", () => {
  const observation = {
    generation: 2, sim_time: 4,
    self_pose: [2, 3, Math.PI / 2],
    objects: [
      {label: "Ball", position_robot: [0, 2, .1]},
      {label: "Opponent", position_robot: [1, 0, .4], robot_id: "fake"},
      {label: "Person", position_robot: [0, -1, .5]},
      {label: "Goalpost", position_robot: [0, 0, 0]},
      {label: "Opponent", position_robot: [1, 2]},
    ],
  };
  const player = {observation, visible: ["not-detected"], sees_ball: true};
  const frame = {t: 5, sim_time_s: 4.1, generation: 2, players: {self:player}};
  const pos = values => values.map(v => Math.round(v * 100) / 100 || 0);
  const blue = observedObjects(player, 1, frame), red = observedObjects(player, 2, frame);
  assert.deepEqual(pos(blue.ball), [0, 3, .1]);
  assert.deepEqual(pos(red.ball), [0, -3, .1]);
  assert.deepEqual(pos(red.selfPose), [-2, -3, -1.57]);
  const swapped = {observation: {...observation, blue_defends: "right"}};
  assert.deepEqual(observedObjects(swapped, 1, frame), red);
  assert.deepEqual(observedObjects(swapped, 2, frame), blue);
  assert.deepEqual(observedObjects(player, 1, {...frame, half: 2}), blue);
  assert.deepEqual(red.robots.map(({point, ...rest}) => ({point: pos(point), ...rest})), [
    {point: [-2, -4, .4], opponent: true}, {point: [-3, -3, .5], opponent: false},
  ]);
  assert.equal(observedObjects(player, 2, {...frame, generation: 3}), null);
  assert.equal(observedObjects(player, 2, {...frame, sim_time_s: 3}), null);

  const makePose = (x, height) => [x, 0, height, 1, 0, 0, 0];
  const pack = (x, height) => Buffer.from(new Float32Array([
    ...makePose(x, height), ...makePose(2, .2), ...makePose(3, .3),
  ]).buffer).toString("base64");
  const scene = {robot_ids:["self", "not-detected"], dt:.02, pose_widths:{self:7, "not-detected":7}};
  const render = recordedMotion(scene, [
    {...frame, t:4.9, sim_time_s:4, motion:pack(8, .51)}, {...frame, motion:pack(9, .76)},
  ]);
  const local = render(1, 5, "self", true, red);
  assert.deepEqual(Object.keys(local.poses), ["self"]);
  assert.deepEqual(pos([...local.poses.self.slice(0, 3)]), [-2, -3, .51]);
  assert.deepEqual(pos([...local.poses.self.slice(3, 7)]), [.71, 0, 0, -.71]);
  assert.deepEqual(pos(local.ball.slice(0, 3)), [0, -3, .1]);
  assert.deepEqual(Object.keys(render(1, 5, "self", true, {...red, sampleTime: 3}).poses), []);
  assert.deepEqual(Object.keys(render(1, 5, "self", true, null).poses), []);
  assert.equal(render(1, 5, "self", true, null).ball, null);
  assert.equal(render(1, 5, "self", false).ball[0], 3);
});

test("archive decoding keeps mixed robot pose widths aligned with the ball", () => {
  const robotIds = ["skater", "striker"];
  const scene = {robot_ids: robotIds, dt: .02, pose_widths: {skater: 7, striker: 9}};
  const encode = (...frames) => Buffer.from(new Float32Array(frames.flat()).buffer).toString("base64");
  const snapshot = x => [
    x, 2, 3, 1, 0, 0, 0,
    4, x, 6, 1, 0, 0, 0, .25, -.25,
    7, 8, x, 1, 0, 0, 0,
  ];
  const players = {skater: {visible: [], sees_ball: true}};
  const decode = recordedMotion(scene, [
    {t: 0, generation: 1, players, motion: encode(snapshot(0))},
    {t: .04, generation: 1, players, motion: encode(snapshot(1), snapshot(2))},
  ]);
  const between = decode(0, .03, "skater", false);
  assert.deepEqual([...between.poses.skater], [1, 2, 3, 1, 0, 0, 0]);
  assert.deepEqual([...between.poses.striker], [4, 1, 6, 1, 0, 0, 0, .25, -.25]);
  assert.deepEqual([...between.ball], [7, 8, 1, 1, 0, 0, 0]);
  const local = decode(1, .04, "skater", true);
  assert.deepEqual(Object.keys(local.poses), ["skater"]);
  assert.equal(local.ball[2], 2);
});

test("replay loads old scene order and accepts opaque recording fields without a decision schema", () => {
  const player = {pose: [0, 0, 0], decision: {custom: ["arbitrary", "format"]}, observation: {extension: true}};
  const frame = {t: 0, generation: 1, score: [0, 0], players: {blue: player}};
  const data = {version: 1, teams: {blue: 1}, numbers: {blue: 2}, field: {length: 9, width: 6}, frames: [frame]};
  assert.equal(validateRecording(data), data);
  const old = {...data, scene: {seats: ["blue"]}};
  assert.deepEqual(validateRecording(old).scene.robot_ids, ["blue"]);
  assert.equal(old.scene.robot_ids, undefined);
  assert.throws(() => validateRecording({...data, frames: [frame, {...frame}]}), /时间/);
  assert.throws(() => validateRecording({...data, frames: [{...frame, players: {blue: {...player, visible: ["unknown"]}}}]}), /球员/);
});

test("playhead follows recorded time and match navigation indexes only scoreboard, half and generation changes", () => {
  const initial = {t: .1, score: [0, 0], half: 1, generation: 1};
  const frames = [initial,
    {...initial, t: .3, players: {a: {decision: {intent: "shoot"}}}},
    {...initial, t: .4, score: [1, 0]},
    {...initial, t: .5, score: [1, 0], half: 2},
    {...initial, t: .7, score: [1, 0], half: 2, generation: 2},
  ];
  assert.equal(frameAt(frames, -.2), 0);
  assert.equal(frameAt(frames, .4), 2);
  assert.equal(frameAt(frames, .49), 2);
  assert.equal(frameAt(frames, .9), 4);
  assert.deepEqual(matchEvents(frames), [
    {i: 2, score: true, half: false, generation: false},
    {i: 3, score: false, half: true, generation: false},
    {i: 4, score: false, half: false, generation: true},
  ]);
  assert.equal(ballDistance({pose: [3, 4, 0]}, [0, 0]), 5);
  assert.equal(ballDistance({pose: [3, 4, 0]}, null), null);
});
