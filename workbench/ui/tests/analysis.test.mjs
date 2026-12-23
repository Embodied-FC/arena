import assert from "node:assert/strict";
import test from "node:test";
import { advantage, attackEvents, commandsFor, compareForecast, frameAt, gaitInfo, oppositionEvents, paceEvents, recordedMotion, replayFocus } from "../../match/analysis-field.js";

test("step targets are neither tactics nor body headings; zero and missing data have no velocity arrow", () => {
  const walk = {skill:"walk", vx:0, vy:1, vtheta:0};
  assert.equal(gaitInfo(walk, Math.PI/2).vector.heading, Math.PI);
  assert.equal(gaitInfo({...walk, skill:"chase", vx:-1, vy:0}, 0).vector.heading, Math.PI);
  assert.equal(gaitInfo({...walk, vy:0}, 1).vector, null);
  assert.equal(gaitInfo({...walk, vy:0, vtheta:-1}, 1).vector.kind, "right");
  assert.equal(gaitInfo({...walk, vy:0, vtheta:1}, 1).vector.kind, "left");
  const shot = {skill:"shoot", speed:2.22, heading_world:-2.026, foot:1};
  assert.equal(gaitInfo(shot, 2.5).vector.heading, -2.026);
  assert.match(gaitInfo(shot, 2.5).detail, /左脚.*-116°.*2.22/);
  assert.equal(gaitInfo({...shot, skill:"shoot_stream"}, 2.5).vector.kind, "shoot");
  const carry = {skill:"dribble", heading_world:.123, speed:.5};
  assert.equal(gaitInfo(carry, -2).vector.heading, .123);
  assert.equal(gaitInfo({...carry, stop:true}, 1).vector, null);
  const legacy = {pose:[1,2,3], skill:"shoot", upright:true, decision:{target:[4,5]}};
  assert.equal(commandsFor({players:{red:legacy}}, "red", false).red.vector, null);
});

test("a fallen Hold is distinct from active recovery, retry cooldown and exhaustion", () => {
  const failed = {attempt:3, limit:3, failure:"still_not_upright"};
  const hold = {skill:"hold", seq:300, down:true, recovery:failed};
  assert.match(gaitInfo(hold).state, /倒地.*3\/3.*次数用尽/);
  assert.match(gaitInfo(hold).label, /保持.*Hold #300/);
  const retry = gaitInfo({...hold, recovery:{...failed, retry_s:1.8}});
  assert.match(retry.state, /冷却 1.80 s/);
  assert.doesNotMatch(retry.state, /用尽/);
  const getUp = gaitInfo({skill:"get_up", prone:true, recovery:{attempt:3, limit:3}});
  assert.equal(getUp.detail, "俯卧起身");
  assert.doesNotMatch(getUp.state, /用尽/);
});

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
  const motion = recordedMotion({seats:["a","b"], dt:.02}, frames);
  const commands = (time, local=false) => commandsFor(frames[0], "a", local, motion(0,time,"a",local));
  assert.equal(commands(.08).a.code, "Shoot");
  assert.equal(commands(.04).a.code, "Hold");
  assert.ok(Math.abs(commands(.039).a.vector.heading - Math.PI/2) < 1e-6);
  assert.deepEqual(Object.keys(commands(.08,true)), ["a"]);
  assert.deepEqual(Object.keys(motion(0,.08,"a",true).gaits), ["a"]);
  assert.equal(commands(.08,true).a.code, "Walk");
  frames[1].generation++;
  assert.equal(commands(.08).a.code, "Walk");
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
  const motion = recordedMotion({seats: ["red","blue"], dt: .02}, frames);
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

test("separate repeated kicks, not streaming updates; keep simultaneous players", () => {
  const seats = ["blue_2", "red_2"];
  const frames = ["carry", "carry", "shoot", "shoot", "shoot", "shoot"].map((intent,i) => {
    const seq = [1, 2, 3, 3, 4, 4][i];
    const plan = {t: .1*i, intent, seq, candidates: [{reason: i === 3 ? "shooting" : "chosen"}]};
    return {generation: i === 5 ? 2 : 1, players: {
      blue_2: {decision: plan}, red_2: {decision: {...plan, seq: undefined}},
    }};
  });
  assert.deepEqual(attackEvents(frames, seats).map(e => [e.i, e.seat]),
    [0,2,4,5].flatMap(i => seats.map(id => [i,id])));
});

test("open the longest continuous carry without joining different restarts or pilots", () => {
  const frames = Array.from({length: 7}, (_, i) => ({
    generation: i < 2 ? 0 : 1,
    players: {red_3: {pilot: i < 4 ? "a" : "b", decision: {intent: "carry"}}},
  }));
  const events = attackEvents(frames, ["red_3"]);
  assert.equal(replayFocus(frames, events).i, 4);
  assert.equal(replayFocus(frames, [{i: 1, kind: "pass"}]).i, 1);
  assert.equal(replayFocus(frames, []), undefined);
});

test("opposition timeline keeps runs, new marks and restarts separate; legacy frames are optional", () => {
  const sample = (candidates, generation=1) => ({
    generation, players: {blue_4: {pilot:"team", decision:{candidates}}, red_2: {decision:null}},
  });
  const cover = {kind:"cover", chosen:true, reason:"cut_lane", threat:"red_5"};
  const blocked = {kind:"pass", chosen:false, reason:"intercept", threat:"red_2"};
  const frames = [sample([cover]), sample([cover]), sample([{...cover, threat:"red_3"}]),
    sample([blocked]), sample([blocked],2), sample([{kind:"pass", reason:"intercept"}],2),
    sample([{...blocked, kind:"through"}],2)];
  const events = oppositionEvents(frames, ["blue_4","red_2"]);
  assert.deepEqual(events.map(e=>[e.i,e.kind,e.threat]), [
    [0,"cut_lane","red_5"], [2,"cut_lane","red_3"], [3,"intercept","red_2"], [4,"intercept","red_2"],
    [6,"intercept","red_2"],
  ]);
  assert.deepEqual(oppositionEvents(frames, ["red_2"]), []);
});

test("opposition shows one event per seat with chosen shielding before through and pass risks", () => {
  const rejected = {kind:"pass", reason:"blocked", threat:"red_2"};
  const through = {kind:"through", reason:"intercept", threat:"red_5"};
  const shield = {kind:"carry", chosen:true, reason:"shield", threat:"red_3"};
  const frames = [[rejected, through], [through, rejected], [rejected, through, shield],
    [shield], [rejected, {kind:"pass", chosen:true, reason:"chosen"}]]
    .map(candidates => ({generation:1, players:{blue_4:{decision:{candidates}}}}));
  assert.deepEqual(oppositionEvents(frames, ["blue_4"]).map(e => [e.i,e.action,e.kind,e.threat]), [
    [0,"through","intercept","red_5"], [2,"carry","shield","red_3"], [4,"pass","blocked","red_2"],
  ]);
});

test("motor control appears in opposition only for chosen plans with a tracked opponent", () => {
  const trap = {kind:"receive", chosen:true, reason:"motor_trap", threat:"red_4"};
  const shield = {...trap, reason:"motor_shield"};
  const frames = [{...trap, threat:null}, trap, trap, shield, {...shield, chosen:false}, shield]
    .map(c => ({generation:1, players:{blue_4:{decision:{candidates:[c]}}}}));
  assert.deepEqual(oppositionEvents(frames, ["blue_4"]).map(e => [e.i,e.kind]), [
    [1,"motor_trap"], [3,"motor_shield"], [5,"motor_shield"],
  ]);
});

test("pace events keep simultaneous starts but not repeated frames, holds or abstentions", () => {
  const sample = (t, phase, applied=true, generation=0) => {
    const players = {};
    for (const [seat, threat] of [["blue_3","blue_4"], ["blue_4","blue_3"]]) {
      const pace = {phase, applied, reason:"keep_right", threat};
      players[seat] = {decision:{t, candidates:[{chosen:true, pace}]}};
    }
    players.red_1 = {decision:null};
    return {players, generation, t:t+.04};
  };
  const frames = [sample(.3,"start"), sample(.3,"start"), sample(.4,"hold"), sample(.5,"start",false),
    sample(.6,"start"), sample(.6,"start",true,1)];
  const events = paceEvents(frames, ["blue_3","blue_4","red_1"]);
  assert.equal(events[0].issued, .3);
  assert.notEqual(frames[events[0].i].t, events[0].issued);
  assert.deepEqual(events.map(e=>[e.i,e.kind,e.seat,e.threat]), [0,4,5].flatMap(i => [
    [i,"keep_right","blue_3","blue_4"],[i,"keep_right","blue_4","blue_3"]]));
});

test("pitch control is signed in seconds, respects heading and requires both sides", () => {
  const players = [[1, -3, 0, 0], [2, 3, 0, Math.PI]];
  assert.equal(advantage(players, 0, 0), 0);
  assert.ok(advantage(players, -1, 0) > 0);
  assert.equal(advantage(players, -1, 0), -advantage(players, 1, 0));
  players[0][3] = Math.PI;
  assert.ok(Math.abs(advantage(players, 0, 0) + .32 * Math.PI) < 1e-9);
  assert.equal(advantage(players.slice(1), 0, 0), null);
  assert.equal(advantage([], 0, 0), null);
});

const sample = (t, ball, generation = 1) => ({
  t, ball, generation,
  players: { blue_2: { decision: { t: .02, forecast: [3, 4] } } },
});

test("playhead uses the last observed frame; forecast uses decision time, not sample time", () => {
  const frames = [sample(.1, [0, 0]), sample(.4, [1, 2]), sample(.5, [6, 12])];
  assert.equal(frameAt(frames, -.2), 0);
  assert.equal(frameAt(frames, .4), 1);
  assert.equal(frameAt(frames, .49), 1);
  assert.equal(frameAt(frames, .9), 2);
  const result = compareForecast(frames, 0, "blue_2");
  assert.ok(Math.abs(result.error - 1) < 1e-9);
  assert.ok(Math.abs(result.xy[1] - 4) < 1e-9);
  assert.equal(compareForecast(frames, 0, "red_2"), null);
});

test("no made-up ground truth at placements, recording gaps or end of match", () => {
  const start = sample(.1, [0, 0]);
  assert.equal(compareForecast([start, sample(.42, [3, 4])], 0, "blue_2").error, 0);
  for (const end of [
    [sample(.4, [0, 0])],
    [sample(.42, [0, 0], 2)],
    [sample(.4, [0, 0]), sample(.5, [1, 1], 2)],
    [sample(.4, [0, 0]), sample(.6, [1, 1])],
    [sample(.42, null)],
  ]) assert.equal(compareForecast([start, ...end], 0, "blue_2"), null);
});
