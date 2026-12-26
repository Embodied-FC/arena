import * as T from "/vendor/three/three.module.js";
import { Arena } from "/arena.js";
import { replayRigReader, replayTextureUrl } from "/robot-rig.js";
import { exposurePose, recordedMotion, visibleRobots } from "./analysis-field.js";

const lime = "#d5ff70", cyan = "#78fff1", ink = "#082b33";

// Keep the selection on the displayed body and mark detections at exposure time.
function highlights(world, robotIds) {
  function mark(radius, width, color, order) {
    const item = new T.Mesh(new T.RingGeometry(radius-width/2, radius+width/2, 64),
      new T.MeshBasicMaterial({color, toneMapped:false, fog:false, transparent:true, depthWrite:false}));
    item.renderOrder = order;
    world.add(item);
    return item;
  }
  const ball = mark(.215, .044, cyan, 3);
  const outline = mark(.5, .093, ink, 3), selected = mark(.5, .062, lime, 4);
  const heading = mark(.07, .10, lime, 4);
  const others = robotIds.map(() => mark(.42, .046, cyan, 3));
  function move(item, q) {
    item.visible = Boolean(q);
    if (q) item.position.set(q[0], q[1], .015);
  }
  return (pose, robotId, player, sight, observation, local) => {
    move(ball, observation ? observation.ball : sight && player.sees_ball && sight.ball);
    const own = pose.poses[robotId];
    const selfPose = local ? observation?.selfPose : null;
    move(outline, selfPose ?? own);
    move(selected, selfPose ?? own);
    const [x, y, yaw] = selfPose ?? [];
    move(heading, selfPose && !own && [x + .49 * Math.cos(yaw), y + .49 * Math.sin(yaw)]);
    const visible = visibleRobots(player);
    others.forEach((ring, i) => move(ring, observation ? observation.robots[i]?.point : sight?.poses[visible[i]]));
  };
}

function playerTags(host, arena, data, select, pin) {
  const tags = new Map(), head = new T.Vector3();
  const locator = document.createElement("i");
  locator.className = "ball-locator";
  locator.hidden = true;
  host.append(locator);
  let targets = [], start;
  for (const id of data.scene.robot_ids) {
    const btn = document.createElement("button");
    btn.className = "tag";
    btn.style.setProperty("--team", data.teams[id] === 1 ? "#1260c3" : "#c61937");
    btn.textContent = data.numbers[id];
    btn.setAttribute("aria-label", `选中${data.teams[id] === 1 ? "蓝" : "红"}${data.numbers[id]}号`);
    btn.onclick = () => select(id);
    host.append(btn);
    tags.set(id, btn);
  }
  const canvas = arena.canvas;
  canvas.onpointerdown = e => { start = [e.clientX,e.clientY]; };
  canvas.onclick = e => {
    if (!start || Math.hypot(e.clientX-start[0], e.clientY-start[1]) > 5) return;
    const box = canvas.getBoundingClientRect();
    let best, dist = Infinity;
    for (const p of targets) {
      const d = Math.hypot(e.clientX-box.left-p.x, e.clientY-box.top-p.y);
      if (d < p.r && d < dist) { best = p.id; dist = d; }
    }
    if (best) select(best);
    else {
      const p = arena.pickTacticalPoint(e.clientX, e.clientY);
      if (p) pin([p.x,p.y]);
    }
  };
  return (robotId, layers) => {
    const occupied = [], {w,h} = arena;
    const fullPitch = data.field.length > 50 && ["top","broadcast"].includes(arena.mode);
    locator.hidden = true;
    if (!layers.local && layers.surface?.marker) {
      const [x,y] = layers.surface.marker;
      const probe = arena.project({x,y});
      if (!probe.behind) occupied.push({x:probe.x, y:probe.y-11, width:32});
    }
    if (arena.frame.ball) {
      const ball = arena.project(arena.frame.ball);
      if (!ball.behind) occupied.push({x:ball.x, y:ball.y-11, width:26});
      if (fullPitch && !ball.behind) {
        locator.style.transform = `translate(${ball.x-5}px,${ball.y-5}px)`;
        locator.hidden = false;
      }
    }
    targets = [];
    for (const id of [robotId, ...data.scene.robot_ids.filter(s => s !== robotId)]) {
      const own = id === robotId, unit = arena.units.get(id), btn = tags.get(id);
      btn.hidden = true;
      if (!unit.root.visible || (own && arena.mode === "eye")) continue;
      const top = arena.project(unit.head.getWorldPosition(head));
      const body = arena.project(unit.root.position);
      if (body.behind || body.x < 0 || body.x > w || body.y < 0 || body.y > h) continue;
      targets.push({id, x: body.x, y: body.y, r: Math.max(16, Math.min(60, Math.abs(body.y-top.y)))});
      const width = 25;
      const clampX = x => T.MathUtils.clamp(x, width/2+3, w-width/2-3);
      let x = clampX(top.x), y = Math.max(4, Math.min(body.y, top.y) - 29);
      const clashes = () => occupied.some(r => Math.abs(x-r.x) < (width+r.width)/2+3 && Math.abs(y-r.y) < 27);
      // Try a small horizontal nudge before stacking labels far above a crowd.
      while (clashes()) {
        const shift = width / 2 - 9;
        x = clampX(top.x + shift);
        if (!clashes()) break;
        x = clampX(top.x - shift);
        if (!clashes() || y <= 29) break;
        x = clampX(top.x);
        y -= 27;
      }
      if (clashes()) continue;
      occupied.push({x,y,width});
      btn.style.transform = `translate(${Math.round(x-width/2)}px,${Math.round(y)}px)`;
      btn.style.width = `${width}px`;
      btn.style.setProperty("--pointer", `${T.MathUtils.clamp(top.x-x+width/2, 7, width-7)}px`);
      btn.setAttribute("aria-pressed", String(own));
      btn.hidden = false;
    }
  };
}

export async function createScene(host, data, select, invalidate, failed, pin) {
  const assets = window.analysisAssets;
  const readRig = replayRigReader(data, assets);
  T.DefaultLoadingManager.setURLModifier(path => replayTextureUrl(path, data, assets));
  T.DefaultLoadingManager.onLoad = invalidate;
  const settings = {quality:"balanced", shadows:true, finish:"silver", fps:60, reduced:true,
    standFocus:false, distance:10, angle:40};
  const arena = new Arena(host, () => { if (arena.status === "error") failed(); }, settings);
  const {lens,lenses,rigs,ball_radius} = data.scene;
  const token = assets ? null : sessionStorage.getItem("touchline-referee");
  await arena.attach(token, {field:data.field, teams:data.teams, player_numbers:data.numbers,
    lens,lenses,rigs,ball_radius}, {readRig,invalidate});
  if (!arena.rig) throw Error("机器人模型不可用");
  const track = highlights(arena.world, data.scene.robot_ids);
  const tags = playerTags(host, arena, data, select, pin);
  const motion = recordedMotion(data.scene, data.frames);
  let previous;
  return {
    draw(index, cursor, robotId, layers, mode, redraw) {
      const frame = data.frames[index];
      const pose = motion(index, cursor, robotId, layers.local, layers.observation, layers.geometricSeat);
      if (!redraw && previous === pose.sim_time) return;
      previous = pose.sim_time;
      if (redraw) arena.setTacticalSurface(layers.surface, {immediate: true, point: layers.surface?.marker});
      const player = frame.players[robotId];
      track(pose, robotId, player, layers.geometricSeat ? null : exposurePose(data.scene, robotId, player) ?? pose,
        layers.observation, layers.local);
      // The local view can lose sight of the ball. Frame the observer until it returns.
      const camera = mode === "auto" && !pose.ball ? "follow" : mode;
      if (arena.mode !== camera) arena.setCamera(camera);
      arena.robotId = robotId;
      arena.latest = arena.replay = pose;
      arena.camera.near = ["top","broadcast"].includes(mode) ? .55 : .035;
      settings.distance = host.clientWidth < 560 ? 11 : 10;
      arena.render(performance.now());
      if (arena.frame) tags(robotId, layers);
      return {gait: pose.gaits[robotId], sim_time: pose.sim_time};
    },
    dispose() { arena.detach(); host.replaceChildren(); },
  };
}
