import * as T from "/vendor/three/three.module.js";
import { Arena } from "/arena.js";
import { bytes64, commandsFor, gaitGlyph, recordedMotion } from "./analysis-field.js";

const lime = "#d5ff70", cyan = "#78fff1", gold = "#ffca42", ink = "#082b33";

// One transparent pitch decal, in metres. Depth testing keeps the analysis
// beneath the ball and players, even when seen through a robot's camera.
function pitchOverlay(world, field) {
  const surface = document.createElement("canvas");
  const {length, width} = field, margin = .6;
  // Bound the texture uploaded for every decision frame on a full-size pitch.
  const scale = Math.min(64, 2048 / (length + margin * 2));
  surface.width = Math.round((length + margin * 2) * scale);
  surface.height = Math.round((width + margin * 2) * scale);
  const ctx = surface.getContext("2d"), map = new T.CanvasTexture(surface);
  map.colorSpace = T.SRGBColorSpace;
  map.anisotropy = 4;
  const overlay = new T.Mesh(new T.PlaneGeometry(surface.width / scale, surface.height / scale),
    new T.MeshBasicMaterial({map, transparent: true, depthWrite: false, toneMapped: false, fog: false}));
  overlay.position.z = .012;
  overlay.renderOrder = 2;
  world.add(overlay);
  const line = (a, b, color, size, dash = []) => {
    ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]);
    ctx.lineWidth = size; ctx.strokeStyle = color;
    ctx.setLineDash(dash); ctx.stroke(); ctx.setLineDash([]);
  };
  const ring = (p, r, color, size) => {
    ctx.beginPath(); ctx.arc(p[0], p[1], r, 0, Math.PI * 2);
    ctx.lineWidth = size; ctx.strokeStyle = color; ctx.stroke();
  };
  function arrow(a, b, color) {
    if (!a || !b) return;
    const angle = Math.atan2(b[1]-a[1], b[0]-a[0]);
    const n = Math.min(.32, .3 * Math.hypot(b[1]-a[1], b[0]-a[0]));
    line(a, b, ink + "aa", .12);
    line(a, b, color, .073);
    ctx.save(); ctx.translate(b[0], b[1]); ctx.rotate(angle);
    ctx.beginPath(); ctx.moveTo(0, 0); ctx.lineTo(-n, .56*n); ctx.lineTo(-n, -.56*n);
    ctx.fillStyle = color; ctx.fill(); ctx.restore();
    ring(b, .205, color, .045);
  }
  return (data, frame, seat, layers, result, preview) => {
    const player = frame.players[seat], plan = player.decision;
    ctx.resetTransform();
    ctx.clearRect(0, 0, surface.width, surface.height);
    ctx.translate(surface.width/2, surface.height/2);
    const heat = !layers.local && layers.surface;
    if (heat) {
      ctx.globalAlpha = heat.mode === "control" ? .72 : 1;
      ctx.drawImage(heat.canvas, -length*scale/2, -width*scale/2, length*scale, width*scale);
      ctx.globalAlpha = 1;
    }
    ctx.scale(scale, -scale);
    if (layers.sight) {
      if (player.vision.length) {
        ctx.beginPath();
        for (const p of player.vision) ctx.lineTo(p[0],p[1]);
        ctx.closePath(); ctx.fillStyle = cyan + "32"; ctx.fill();
        ctx.lineWidth = .036; ctx.strokeStyle = cyan;
        ctx.setLineDash([.17,.10]); ctx.stroke(); ctx.setLineDash([]);
      }
      if (!player.sees_ball && plan?.memory) {
        ctx.setLineDash([.10,.065]); ring(plan.memory, .25, gold, .06); ctx.setLineDash([]);
        if (plan.estimate) line(plan.memory, plan.estimate, gold, .045, [.08,.07]);
      }
    }
    if (layers.routes && plan) {
      for (const c of plan.candidates) {
        if (c.kind !== "pass" || !c.target || c.chosen || !plan.estimate) continue;
        line(plan.estimate, c.target, "#ffffffdb", .045, [.19,.13]);
        ring(c.target, .13, "white", .04);
      }
      const from = ["shoot","carry","pass","clear","through"].includes(plan.intent) ? plan.estimate : player.pose;
      arrow(from, plan.target, lime);
      if (preview && !preview.chosen) arrow(plan.estimate, preview.target, "#ff9784");
    }
    if (layers.forecast && plan?.forecast) {
      const [x,y] = plan.forecast;
      ctx.save(); ctx.translate(x,y); ctx.rotate(Math.PI/4);
      ctx.strokeStyle = gold; ctx.lineWidth = .052; ctx.strokeRect(-.15,-.15,.3,.3);
      ctx.restore();
      if (!layers.local && result) {
        line(plan.forecast, result.xy, gold, .052, [.075,.055]);
        ring(result.xy, .107, ink, .092);
        ring(result.xy, .107, "#fff", .046);
      }
    }
    if (heat?.marker) {
      const r = Math.min(.74, length / 75);
      ring(heat.marker, r, ink, r*.55);
      ring(heat.marker, r, "#fff8b0", r*.28);
      ring(heat.marker, r*.12, "#fff", r*.2);
    }
    map.needsUpdate = true;
  };
}

// Highlight physical objects at pose cadence. The texture above is deliberately
// fixed to the observations used to make the decision, not the moving objects.
function highlights(world, seats) {
  function mark(radius, width, color, order) {
    const item = new T.Mesh(new T.RingGeometry(radius-width/2, radius+width/2, 64),
      new T.MeshBasicMaterial({color, toneMapped:false, fog:false, transparent:true, depthWrite:false}));
    item.renderOrder = order;
    world.add(item);
    return item;
  }
  const ball = mark(.215, .044, cyan, 3);
  const outline = mark(.5, .093, ink, 3), selected = mark(.5, .062, lime, 4);
  const others = seats.map(() => mark(.42, .046, cyan, 3));
  function move(item, q) {
    item.visible = Boolean(q);
    if (q) item.position.set(q[0], q[1], .015);
  }
  return (pose, seat, player, sight) => {
    move(ball, sight && player.sees_ball && pose.ball);
    move(outline, pose.poses[seat]);
    move(selected, pose.poses[seat]);
    others.forEach((ring,i) => move(ring, sight && pose.poses[player.visible[i]]));
  };
}

function gaitMarkers(world, capacity) {
  const groups = new Map(), transform = new T.Object3D();
  const plane = new T.PlaneGeometry(2, 2);
  function group(kind) {
    if (groups.has(kind)) return groups.get(kind);
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 192;
    const ctx = canvas.getContext("2d");
    ctx.translate(96, 96); ctx.scale(96, 96);
    gaitGlyph(ctx, kind);
    const map = new T.CanvasTexture(canvas);
    map.colorSpace = T.SRGBColorSpace;
    map.anisotropy = 4;
    const mesh = new T.InstancedMesh(plane,
      new T.MeshBasicMaterial({map, transparent:true, depthWrite:false, toneMapped:false, fog:false}), capacity);
    mesh.count = 0;
    mesh.frustumCulled = false;
    mesh.renderOrder = 5;
    groups.set(kind, mesh);
    world.add(mesh);
    return mesh;
  }
  return (pose, commands, enabled) => {
    for (const mesh of groups.values()) mesh.count = 0;
    if (!enabled) return;
    for (const [id, {vector}] of Object.entries(commands)) {
      const q = pose.poses[id];
      if (!q || !vector) continue;
      const mesh = group(vector.kind);
      transform.position.set(q[0], q[1], .021);
      transform.rotation.z = vector.heading;
      transform.scale.setScalar(vector.length);
      transform.updateMatrix();
      mesh.setMatrixAt(mesh.count++, transform.matrix);
    }
    for (const mesh of groups.values()) if (mesh.count) mesh.instanceMatrix.needsUpdate = true;
  };
}

function playerTags(host, arena, data, select, pin) {
  const tags = new Map(), head = new T.Vector3();
  const locator = document.createElement("i");
  locator.className = "ball-locator";
  locator.hidden = true;
  host.append(locator);
  let targets = [], start;
  for (const id of data.scene.seats) {
    const btn = document.createElement("button");
    btn.className = "tag";
    btn.style.setProperty("--team", data.teams[id] === 1 ? "#1260c3" : "#c61937");
    const number = document.createElement("b"), role = document.createElement("span");
    number.textContent = data.numbers[id];
    btn.setAttribute("aria-label", `选中${data.teams[id] === 1 ? "蓝" : "红"}${data.numbers[id]}号`);
    btn.append(number,role);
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
      const p = arena.unproject(e.clientX-box.left, e.clientY-box.top);
      if (p) pin([p.x,p.y]);
    }
  };
  return (seat, frame, layers, names, commands) => {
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
    for (const id of [seat, ...data.scene.seats.filter(s => s !== seat)]) {
      const own = id === seat, unit = arena.units.get(id), btn = tags.get(id);
      btn.hidden = true;
      if (layers.local && !own) btn.lastChild.textContent = "";
      if (!unit.root.visible || (own && arena.mode === "eye")) continue;
      const top = arena.project(unit.head.getWorldPosition(head));
      const body = arena.project(unit.root.position);
      if (body.behind || body.x < 0 || body.x > w || body.y < 0 || body.y > h) continue;
      targets.push({id, x: body.x, y: body.y, r: Math.max(16, Math.min(60, Math.abs(body.y-top.y)))});
      const p = frame.players[id], cmd = commands[id];
      const role = cmd && (cmd.down ? "倒地" :
        p.decision?.intent === "unavailable" && layers.gait ? "" : names[p.decision?.intent] || p.decision?.intent);
      const action = layers.gait && cmd?.action;
      const compact = fullPitch && w < 760 && !own;
      const text = compact ? "" : action && action !== "无记录"
        ? (role && role !== action && (own || w >= 620) ? `${role}·${action}` : action)
        : (role && (own || w >= 620) ? role : "");
      const width = text ? 33 + text.length * 12 : 23;
      const clampX = x => T.MathUtils.clamp(x, width/2+3, w-width/2-3);
      let x = clampX(top.x), y = Math.max(4, Math.min(body.y, top.y) - (compact ? 29 : 42));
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
      if (btn.lastChild.textContent !== text) btn.lastChild.textContent = text;
      btn.hidden = false;
    }
  };
}

export async function createScene(host, data, select, invalidate, failed, pin) {
  const assets = window.analysisAssets;
  const readRig = assets && (async () => new Response(
    new Blob([bytes64(assets.rig)]).stream().pipeThrough(new DecompressionStream("gzip"))));
  if (assets) T.DefaultLoadingManager.setURLModifier(path => assets.images[path] || path);
  T.DefaultLoadingManager.onLoad = invalidate;
  const settings = {quality:"balanced", shadows:true, finish:"silver", fps:60, reduced:true,
    standFocus:false, distance:10, angle:40};
  const arena = new Arena(host, null, () => { if (arena.status === "error") failed(); }, settings);
  const {lens,ball_radius} = data.scene;
  await arena.attach(null, null, {field:data.field, teams:data.teams, player_numbers:data.numbers,
    lens,ball_radius}, {readRig,invalidate});
  if (!arena.rig) throw Error("T2 模型不可用");
  const paint = pitchOverlay(arena.world, data.field);
  const track = highlights(arena.world, data.scene.seats);
  const markers = gaitMarkers(arena.world, data.scene.seats.length);
  const tags = playerTags(host, arena, data, select, pin);
  const motion = recordedMotion(data.scene, data.frames);
  let previous;
  return {
    draw(index, cursor, seat, layers, result, mode, preview, names, redraw) {
      const frame = data.frames[index];
      const pose = motion(index, cursor, seat, layers.local);
      if (!redraw && previous === pose.sim_time) return;
      previous = pose.sim_time;
      const commands = commandsFor(frame, seat, layers.local, pose);
      if (redraw) paint(data, frame, seat, layers, result, preview);
      track(pose, seat, frame.players[seat], layers.sight);
      markers(pose, commands, layers.gait);
      // The local view can lose sight of the ball. Frame the observer until it returns.
      const camera = mode === "auto" && !pose.ball ? "follow" : mode;
      if (arena.mode !== camera) arena.setCamera(camera);
      arena.seat = seat;
      arena.expected = pose.generation;
      arena.latest = arena.replay = pose;
      arena.camera.near = ["top","broadcast"].includes(mode) ? .55 : .035;
      settings.distance = host.clientWidth < 560 ? 11 : 10;
      arena.render(performance.now());
      if (arena.frame) tags(seat, frame, layers, names, commands);
      return {commands, t: pose.sim_time};
    },
    dispose() { arena.detach(); host.replaceChildren(); },
  };
}
