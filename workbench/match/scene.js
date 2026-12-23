import * as THREE from "/vendor/three/three.module.js";
import { tacticalGroundPoint, tacticalTurf } from "./tactical-turf.js";

const vec = (x, y, z) => new THREE.Vector3(x, y, z);
const flat = color => new THREE.MeshBasicMaterial({ color });
const solid = color => new THREE.MeshStandardMaterial({ color, roughness: 0.76 });

export function makeScene(canvas, initial) {
  const field = initial.field;
  const { length, width, goal_width, goal_height, goal_depth, goal_post_radius, line_width } = field;
  const L = length / 2, W = width / 2;
  const edge = Math.max(field.border_strip_width, goal_depth + .30);
  const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: false });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 1.65));
  const world = new THREE.Scene();
  world.background = new THREE.Color("#0b171e");
  const camera = new THREE.OrthographicCamera();
  world.add(new THREE.HemisphereLight(0xfff1df, 0x718594, 2.15));
  const sun = new THREE.DirectionalLight(0xfff0c9, 2.4);
  sun.position.set(-8, 14, 4);
  world.add(sun);

  function box(w, h, d, mat, x, y, z, group = world) {
    const mesh = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mat);
    mesh.position.set(x, y, z);
    group.add(mesh);
    return mesh;
  }
  box(length + edge * 2, .16, width + edge * 2, solid("#356342"), 0, -.09, 0);
  box(length + edge * 2 + .12, .22, width + edge * 2 + .12, solid("#365048"), 0, -.24, 0);
  const texture = new THREE.TextureLoader().load("/turf.png");
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.wrapS = texture.wrapT = THREE.RepeatWrapping;
  texture.anisotropy = Math.min(8, renderer.capabilities.getMaxAnisotropy());
  texture.repeat.set(5, 5 * width / length);
  const turf = new THREE.Mesh(new THREE.PlaneGeometry(length, width),
    new THREE.MeshBasicMaterial({ map: texture }));
  turf.rotation.x = -Math.PI / 2;
  world.add(turf);
  const turfOverlay = tacticalTurf(world, field, true);

  const white = flat("#e2efca");
  function line(x1, z1, x2, z2) {
    const stripe = box(Math.hypot(x2 - x1, z2 - z1) + line_width, .004, line_width,
      white, (x1 + x2) / 2, .014, (z1 + z2) / 2);
    stripe.rotation.y = -Math.atan2(z2 - z1, x2 - x1);
  }
  for (const z of [-W, W]) line(-L, z, L, z);
  for (const x of [-L, 0, L]) line(x, -W, x, W);
  for (const s of [-1, 1]) {
    const arc = (x, z, radius, start, end) => {
      const at = t => [s*(x + radius*Math.cos(t)), z + radius*Math.sin(t)];
      for (let i=0; i<32; i++) {
        line(...at(start + (end-start)*i/32), ...at(start + (end-start)*(i+1)/32));
      }
    };
    if (field.penalty_arc_radius) {
      const a = Math.acos((field.penalty_area_length-field.penalty_dist)/field.penalty_arc_radius);
      arc(L-field.penalty_dist, 0, field.penalty_arc_radius, Math.PI-a, Math.PI+a);
    }
    if (field.corner_arc_radius) {
      for (const t of [-1,1]) arc(L, t*W, field.corner_arc_radius, Math.PI, Math.PI+t*Math.PI/2);
    }
    for (const [d, w] of [[field.penalty_area_length, field.penalty_area_width], [field.goal_area_length, field.goal_area_width]]) {
      const inner = s * (L - d);
      line(inner, -w / 2, inner, w / 2);
      for (const z of [-w / 2, w / 2]) line(inner, z, s * L, z);
    }
  }
  if (field.circle_radius > line_width) {
    const ring = new THREE.Mesh(new THREE.RingGeometry(field.circle_radius - line_width / 2,
      field.circle_radius + line_width / 2, 64), white);
    ring.rotation.x = -Math.PI / 2;
    ring.position.y = .018;
    world.add(ring);
  }
  for (const x of [0, L - field.penalty_dist, field.penalty_dist - L]) {
    const dot = new THREE.Mesh(new THREE.CircleGeometry(field.penalty_mark_size / 2, 16), white);
    dot.rotation.x = -Math.PI / 2;
    dot.position.set(x, .02, 0);
    world.add(dot);
  }

  const posts = solid("#f1f2df");
  const netMaterial = new THREE.LineBasicMaterial({ color: "#d9eed8", transparent: true, opacity: .33 });
  const bar = goal_post_radius * 2;
  for (const side of [-1, 1]) {
    const x = side * L, back = x + side * goal_depth;
    const half = goal_width / 2 + goal_post_radius, height = goal_height + goal_post_radius;
    for (const z of [-half, half]) {
      box(bar, height, bar, posts, x, height / 2, z);
      box(bar, height, bar, posts, back, height / 2, z);
      box(goal_depth, bar, bar, posts, (x + back) / 2, height, z);
    }
    for (const end of [x, back]) box(bar, bar, 2 * half + bar, posts, end, height, 0);
    const wire = [];
    const strand = (ax, ay, az, bx, by, bz) => wire.push(ax, ay, az, bx, by, bz);
    for (let i = 0; i <= 10; i++) {
      const z = -half + 2 * half * i / 10;
      strand(x, height, z, back, height, z);
      strand(back, height, z, back, 0, z);
    }
    for (let i = 0; i <= 6; i++) {
      const y = height * i / 6, dx = (back - x) * i / 6;
      strand(back, y, -half, back, y, half);
      strand(x + dx, height, -half, x + dx, height, half);
      for (const z of [-half, half]) {
        strand(x, y, z, back, y, z);
        strand(x + dx, 0, z, x + dx, height, z);
      }
    }
    const net = new THREE.BufferGeometry();
    net.setAttribute("position", new THREE.Float32BufferAttribute(wire, 3));
    world.add(new THREE.LineSegments(net, netMaterial));
  }

  const ballRadius = initial.ball_radius;
  const ballTexture = new THREE.TextureLoader().load("/football.png");
  ballTexture.colorSpace = THREE.SRGBColorSpace;
  const ball = new THREE.Mesh(new THREE.SphereGeometry(ballRadius, 20, 12),
    new THREE.MeshStandardMaterial({ color: "#fbf6e1", map: ballTexture, roughness: .72 }));
  world.add(ball);
  const ballLocator = new THREE.Mesh(new THREE.RingGeometry(ballRadius * 1.35, ballRadius * 1.67, 20), flat("#f7e77d"));
  ballLocator.rotation.x = -Math.PI / 2;
  world.add(ballLocator);

  const shell = solid("#c1c8cf"), joint = solid("#313338"), visor = solid("#080e17");
  const kits = [solid("#4a91ee"), solid("#db5546")];
  const shadows = [flat("#8abbfb"), flat("#ffa487")];
  const sides = Object.values(initial.teams).filter((id, i, ids) => ids.indexOf(id) === i).sort((a, b) => a - b);
  const units = new Map();
  const markerScale = length < 6 ? .64 : 1;
  for (const [seat, team] of Object.entries(initial.teams)) {
    const index = Math.min(sides.indexOf(team), 1);
    const unit = new THREE.Group(), body = new THREE.Group();
    const feet = new THREE.Mesh(new THREE.RingGeometry(.24, .276, 24), shadows[index]);
    feet.rotation.x = -Math.PI / 2;
    feet.position.y = .023;
    unit.add(feet);
    const stem = new THREE.Group();
    stem.position.y = .53;
    unit.add(stem);
    stem.add(body);
    box(.26, .34, .38, shell, 0, .25, 0, body);
    box(.21, .13, .28, joint, 0, .045, 0, body);
    box(.22, .20, .24, joint, 0, .53, 0, body);
    box(.014, .072, .185, visor, .114, .54, 0, body);
    for (const z of [-.11, .11]) {
      box(.15, .26, .12, shell, 0, -.11, z, body);
      box(.125, .19, .11, joint, -.012, -.33, z, body);
      box(.235, .10, .125, shell, .04, -.48, z, body);
    }
    for (const z of [-.245, .245]) {
      box(.12, .235, .12, kits[index], .01, .264, z, body);
      box(.10, .17, .10, joint, .04, .073, z, body);
    }
    const label = document.createElement("canvas");
    label.width = 64;
    label.height = 48;
    const ctx = label.getContext("2d");
    ctx.fillStyle = index === 0 ? "#24569d" : "#962f28";
    ctx.beginPath();
    ctx.roundRect(4, 3, 56, 42, 7);
    ctx.fill();
    ctx.fillStyle = "#ffffff";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.font = "bold 29px system-ui";
    ctx.fillText(String(initial.player_numbers[seat]), 32, 25, 46);
    const badge = new THREE.CanvasTexture(label);
    badge.colorSpace = THREE.SRGBColorSpace;
    const number = new THREE.Sprite(new THREE.SpriteMaterial({ map: badge, depthTest: false, depthWrite: false }));
    const badgeSize = Math.max(1, length / 29);
    number.scale.set(.57*badgeSize, .43*badgeSize, 1);
    number.position.y = 1.42;
    number.renderOrder = 4;
    unit.add(number);
    unit.scale.setScalar(markerScale);
    world.add(unit);
    units.set(seat, { unit, stem, body, target: vec(0, 0, 0), yaw: 0 });
  }

  let mode = "broadcast", generation, simTime, frameHandle, ready = false;
  const motion = matchMedia("(prefers-reduced-motion: reduce)");
  const listeners = new AbortController();
  function resize() {
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (!(w && h)) return;
    renderer.setSize(w, h, false);
    const scale = Math.max(length, width, goal_height);
    camera.position.set(mode === "top" ? 0 : .06 * scale, scale * 1.65, mode === "top" ? 0 : scale * 1.33);
    camera.up.set(0, mode === "top" ? 0 : 1, mode === "top" ? -1 : 0);
    camera.lookAt(0, 0, 0);
    camera.updateMatrixWorld();
    const points = [];
    for (const x of [-L - edge, L + edge]) for (const z of [-W - edge, W + edge]) {
      points.push(vec(x, 0, z).applyMatrix4(camera.matrixWorldInverse));
    }
    for (const x of [-L - goal_depth, L + goal_depth]) for (const z of [-goal_width / 2, goal_width / 2]) {
      points.push(vec(x, goal_height, z).applyMatrix4(camera.matrixWorldInverse));
    }
    const halfW = Math.max(...points.map(p => Math.abs(p.x))) * 1.11;
    const minY = Math.min(...points.map(p => p.y)), maxY = Math.max(...points.map(p => p.y));
    const halfH = Math.max((maxY - minY) * .60, halfW * h / w);
    const centerY = (maxY + minY) / 2;
    camera.left = -halfH * w / h;
    camera.right = -camera.left;
    camera.top = centerY + halfH;
    camera.bottom = centerY - halfH;
    camera.near = .01;
    camera.far = scale * 5 + 5;
    camera.updateProjectionMatrix();
  }
  function update(state) {
    const snap = generation !== state.generation || state.paused || state.sim_time_s < simTime;
    generation = state.generation;
    simTime = state.sim_time_s;
    for (const [seat, item] of units) {
      const pose = state.robots[seat];
      item.unit.visible = Boolean(pose);
      if (!pose) continue;
      item.target.set(pose.x, 0, -pose.y);
      item.yaw = pose.yaw;
      const tilted = Math.acos(Math.max(-1, Math.min(1, pose.upright_cos)));
      item.body.rotation.z = -Math.min(Math.PI * .52, tilted);
      item.stem.position.y = .53 - .28 * Math.sin(Math.min(Math.PI / 2, tilted));
      if (snap) {
        item.unit.position.copy(item.target);
        item.unit.rotation.y = item.yaw;
      }
    }
    ball.visible = ballLocator.visible = Boolean(state.ball);
    if (state.ball) {
      const [x, y, z] = state.ball;
      ball.position.set(x, z, -y);
      ballLocator.position.set(x, .027, -y);
    }
  }
  function render(now) {
    for (const { unit, target, yaw } of units.values()) {
      unit.position.lerp(target, .34);
      unit.rotation.y += .34 * Math.atan2(Math.sin(yaw - unit.rotation.y), Math.cos(yaw - unit.rotation.y));
    }
    turfOverlay.advance(now, motion.matches);
    renderer.render(world, camera);
    ready = Boolean(canvas.clientWidth && canvas.clientHeight);
    frameHandle = requestAnimationFrame(render);
  }
  const observer = new ResizeObserver(resize);
  observer.observe(canvas);
  canvas.addEventListener("webglcontextlost", event => {
    event.preventDefault();
    cancelAnimationFrame(frameHandle);
    ready = false;
  }, { signal: listeners.signal });
  canvas.addEventListener("webglcontextrestored", () => {
    resize();
    render(performance.now());
  }, { signal: listeners.signal });
  update(initial);
  resize();
  render(performance.now());
  return {
    update,
    setCamera(value) { mode = value; resize(); },
    setTacticalSurface: turfOverlay.setSurface,
    pickTacticalPoint(clientX, clientY) {
      return ready ? tacticalGroundPoint(canvas, camera, field, clientX, clientY, true) : null;
    },
    detach() {
      ready = false;
      cancelAnimationFrame(frameHandle);
      observer.disconnect();
      listeners.abort();
      turfOverlay.dispose();
      const resources = new Set();
      world.traverse(object => {
        if (object.geometry) resources.add(object.geometry);
        if (object.material) resources.add(object.material);
        if (object.material?.map) resources.add(object.material.map);
      });
      for (const resource of resources) resource.dispose();
      renderer.dispose();
    },
  };
}
