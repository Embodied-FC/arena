import assert from "node:assert/strict";
import test from "node:test";
import { heatModel, intensity } from "../../match/analysis-heat.js";

function setup() {
  const player = (x,y,yaw=0) => ({pose:[x,y,yaw], upright:true, can_act:true});
  return {
    teams:{a:1, b:1, c:2}, field:{type:"fifa_11v11", length:105, width:68, goal_width:7.32},
    frames:[{ball:[0,0], t:0, generation:0, players:{a:player(-.45,0),b:player(7,1),c:player(15,0,Math.PI)}}],
  };
}

test("moving a defender into a lane changes the interception and composite scores, not the goal angle", () => {
  const data=setup(), open=heatModel(data,0,1);
  data.frames[0].players.c.pose=[3.5,0,0];
  const blocked=heatModel(data,0,1);
  assert.equal(open.sender,"a");
  for (const k of ["lane","opportunity"]) assert.ok(open.value(k,7,0)>blocked.value(k,7,0));
  for (const k of ["threat","transition"]) assert.equal(open.value(k,7,0),blocked.value(k,7,0));
  const product=["receive","lane","transition","threat"].reduce((a,k)=>a*open.value(k,7,0),1);
  assert.equal(open.value("opportunity",7,0),product);
  assert.equal(open.value("opportunity",14,0),0);
  assert.equal(open.value("receive",1,1),0);
  assert.equal(intensity("opportunity",0),0);
  assert.ok(intensity("opportunity",.004)<intensity("opportunity",.03));
  assert.equal(intensity("opportunity",.2),1);
});

test("rotating pitch and swapping sides mirrors attack layers and reverses signed control", () => {
  const data=setup(), a=heatModel(data,0,1);
  for(const [id,p] of Object.entries(data.frames[0].players)) {
    data.teams[id]=3-data.teams[id];
    const [x,y,yaw]=p.pose;
    p.pose=[-x,-y,yaw+Math.PI];
  }
  const b=heatModel(data,0,2);
  for (const k of ["receive","lane","transition","threat","opportunity","control"]) {
    const sign = k==="control" ? -1 : 1;
    assert.ok(Math.abs(a.value(k,6,1)-sign*b.value(k,-6,-1))<1e-10,k);
  }
  assert.ok(a.value("threat",48,0)>a.value("threat",48,15));
  assert.ok(b.value("threat",-48,0)>b.value("threat",48,0));
});

test("restart and missing observations cannot create a phantom teammate or safe pass", () => {
  const data=setup(), f=data.frames[0];
  const expected=heatModel(data,0,1).value("receive",7,1);
  const prev=structuredClone(f);
  prev.t=-.1;
  prev.players.b.pose[0]-=.3;
  data.frames.unshift(prev);
  assert.notEqual(heatModel(data,1,1).value("receive",7,1),expected);
  prev.generation=-1;
  assert.equal(heatModel(data,1,1).value("receive",7,1),expected);
  f.players.b.upright=false;
  assert.equal(heatModel(data,1,1).value("receive",7,1),null);
  f.players.c.can_act=false;
  assert.equal(heatModel(data,1,1).value("lane",7,1),null);
  assert.equal(heatModel(data,1,1).value("control",7,1),null);
  f.ball=null;
  assert.equal(heatModel(data,1,1).value("transition",7,1),null);
  assert.ok(heatModel(data,1,1).value("threat",7,1)>0);
});

test("full pitch uses its own reference pace; small pitch keeps the original reference", () => {
  const data=setup();
  const value=()=>heatModel(data,0,1).value("control",1,0);
  assert.ok(Math.abs(value()-(14-1.45)/2.35)<1e-8);
  data.field.type="2025_5v5";
  assert.ok(Math.abs(value()-(14-1.45)/1.55)<1e-8);
});

test("halftime switches goal direction without recoloring teams or signed pitch control", () => {
  const data = setup();
  const blue = heatModel(data, 0, 1), red = heatModel(data, 0, 2);
  data.half = 2;
  const nowBlue = heatModel(data, 0, 1), nowRed = heatModel(data, 0, 2);
  for (const x of [-48, 48]) {
    assert.equal(nowBlue.value("threat", x, 0), red.value("threat", x, 0));
    assert.equal(nowRed.value("threat", x, 0), blue.value("threat", x, 0));
    assert.equal(nowBlue.value("control", x, 0), blue.value("control", x, 0));
  }
});

test("archived frame half and actual defended end override recording defaults", () => {
  const data = setup();
  data.half = 1;
  const first = data.frames[0];
  first.half = 1;
  const next = structuredClone(first);
  next.half = 2;
  next.t = .1;
  next.players.b.pose[0] += .2;
  data.frames.push(next);
  const second = heatModel(data, 1, 1);
  assert.ok(second.value("threat", -48, 0) > second.value("threat", 48, 0));
  const isolated = heatModel({...data, frames: [next]}, 0, 1);
  assert.equal(second.value("receive", 7, 1), isolated.value("receive", 7, 1));

  data.blue_defends = "right";
  next.blue_defends = "left";
  const override = heatModel(data, 1, 1), red = heatModel(data, 1, 2);
  assert.ok(override.value("threat", 48, 0) > override.value("threat", -48, 0));
  assert.ok(red.value("threat", 48, 0) < red.value("threat", -48, 0));
  assert.equal(second.value("control", 1, 0), override.value("control", 1, 0));
});
