import * as T from "/vendor/three/three.module.js";
import { makeStadium, robotMaterials } from "./stadium.js";
import { tacticalGroundPoint, tacticalTurf } from "./tactical-turf.js";
import { linkShadow, FrameBudget, readPoses, samplePose, cameraSmoothingAlpha } from "./timeline.js";

const vec = (...xyz) => new T.Vector3(...xyz);
const clamp = T.MathUtils.clamp;
const point = q => q && ({ x: q[0], y: q[1], z: q[2] });
const quat = ([w, x, y, z]) => new T.Quaternion(x, y, z, w).normalize();
const assets = new Map();
const white = new T.Color(0xffffff);
async function loadRig(level, read = fetch) {
  if (!assets.has(level)) assets.set(level, read(`/t2/${level}.json`).then(async response => {
    if (!response.ok) throw Error(`T2 ${response.status}`);
    return response.json();
  }).catch(error => { assets.delete(level); throw error; }));
  return (await assets.get(level)).map(link => {
    const geometry = new T.BufferGeometry();
    geometry.setAttribute("position", new T.Float32BufferAttribute(link.xyz.map(x => x / 100000), 3));
    if (link.uv) geometry.setAttribute("uv", new T.Float32BufferAttribute(link.uv.map(x => x / 10000), 2));
    geometry.setIndex(link.index);
    geometry.setAttribute("normal", new T.Int8BufferAttribute(link.normal, 3, true));
    geometry.computeBoundingBox();
    const { min, max } = geometry.boundingBox;
    const bounds = Array.from({ length: 8 }, (_, n) =>
      vec(n & 1 ? max.x : min.x, n & 2 ? max.y : min.y, n & 4 ? max.z : min.z));
    return { geometry, bounds, name: link.name, parent: link.parent, joint: link.joint, surface: link.surface,
      pos: vec(...link.pos), axis: vec(...link.axis), bind: quat(link.quat) };
  });
}

function makeRobot(rig, color, shadow) {
  const links = [];
  for (const link of rig) {
    const body = new T.Object3D();
    body.position.copy(link.pos);
    links[link.parent]?.add(body);
    links.push(body);
  }
  const root = links[0], head = links[rig.findIndex(link => link.surface === "head")];
  return { links, root, head, shadow, color: new T.Color(color) };
}

function applyPose(unit, rig, q) {
  const { root, links, shadow } = unit;
  root.visible = shadow.visible = Boolean(q);
  if (!q) return;
  root.position.fromArray(q);
  root.quaternion.set(q[4], q[5], q[6], q[3]).normalize();
  shadow.position.set(q[0], q[1], .009);
  for (let i = 1; i < links.length; i++) {
    const { axis, bind, joint } = rig[i];
    links[i].quaternion.setFromAxisAngle(axis, q[7 + joint]).premultiply(bind);
  }
  root.updateMatrixWorld();
}

function dispose(world, materials) {
  const items = new Set(Object.values(materials || {}));
  if (world.environment) items.add(world.environment);
  world.traverse(node => {
    if (node.isInstancedMesh) items.add(node);
    if (node.geometry) items.add(node.geometry);
    if (node.material) {
      items.add(node.material);
    }
    if (node.shadow) items.add(node.shadow);
  });
  for (const item of items) {
    if (item.isMaterial) for (const value of Object.values(item)) if (value?.isTexture) items.add(value);
    item.dispose();
  }
}

// Keep MuJoCo's Z-up frame throughout, including picking and HUD projection.
export class Arena {
  constructor(host, overlay, change, settings) {
    Object.assign(this, { host, overlay, change, settings, status: "idle", frameAt: 0, zoom: 1 });
    this.budget = new FrameBudget();
    this.camera = new T.PerspectiveCamera(45, 1, .035, 240);
    this.camera.up.set(0, 0, 1);
    this.target = vec();
    this.ray = new T.Raycaster();
    this.frustum = new T.Frustum();
    this.bounds = new T.Sphere(vec(), 1.65);
    this.viewProjection = new T.Matrix4();
    this.free = { yaw: 0, pitch: .48, distance: 8 };
    this.rigs = {};
    this.units = new Map();
    this.render = this.render.bind(this);
  }

  async attach(token, seat, config, playback = null, { poseUrl, startupMs } = {}) {
    this.detach();
    this.playback = playback;
    this.abort = new AbortController();
    const { signal } = this.abort;
    this.status = "loading";
    this.budget = new FrameBudget();
    this.detail = "";
    this.seat = seat;
    this.config = config;
    this.startupMs = startupMs ?? (config.field.length > 50 ? 30000 : 3500);
    this.mode = seat ? this.settings.camera : "broadcast";
    const canvas = this.canvas = document.createElement("canvas");
    canvas.className = "arena-canvas";
    this.host.append(canvas);
    try {
      this.renderer = new T.WebGLRenderer({ canvas, antialias: this.settings.quality !== "lite", alpha: false });
      canvas.addEventListener("webglcontextlost", e => {
        e.preventDefault();
        this.fail("graphics context lost");
      }, { signal });
      this.renderer.shadowMap.type = T.PCFShadowMap;
      this.renderer.toneMapping = T.AgXToneMapping;
      this.renderer.info.autoReset = false;
      this.world = new T.Scene();
      this.ground = makeStadium(this.world, config.field, config.ball_radius);
      this.turfOverlay = tacticalTurf(this.world, config.field);
      this.materials = robotMaterials();
      this.configure();
      this.bindCamera(signal);
      this.started = performance.now();
      // An archive owns its own clock. Never subscribe it to live match poses.
      if (playback) {
        await this.rigs[this.level];
        return;
      }
      this.handle = requestAnimationFrame(this.render);
      await readPoses(token, signal, frame => {
        const now = performance.now();
        this.interval = clamp(now - this.frameAt, 16, 55);
        this.previous = this.latest;
        this.latest = frame;
        this.frameAt = now;
      }, poseUrl);
    } catch (error) {
      if (!signal.aborted) this.fail(error);
    }
  }

  configure() {
    if (!this.renderer || !this.ground) return;
    const { quality, shadows, finish } = this.settings;
    const lite = quality === "lite";
    this.renderer.shadowMap.enabled = !lite && shadows;
    this.world.environment = lite ? null : this.ground.reflection;
    const level = lite ? "lite" : "full";
    if (this.level === level) {
      if (this.batches && this.finish !== finish) this.dress();
      return;
    }
    this.level = level;
    // Without environment reflections, retain more diffuse light on bare metal.
    this.materials.titanium.metalness = lite ? .46 : .82;
    this.materials.steel.metalness = lite ? .52 : .9;
    this.materials.torso.metalness = lite ? .55 : 1;
    const { signal } = this.abort;
    this.rigs[level] ||= loadRig(level, this.playback?.readRig);
    this.rigs[level].then(rig => {
      if (signal.aborted || this.level !== level) return;
      this.rig = rig;
      if (this.batches) {
        this.batches.forEach((batch, i) => batch.geometry = rig[i].geometry);
        this.dress();
        return;
      }
      for (const [seat, team] of Object.entries(this.config.teams)) {
        const unit = makeRobot(rig, team === 1 ? 0x125fda : 0xce163c, this.ground.contact(1.18));
        unit.shadow.material.opacity = .2;
        unit.feet = rig.flatMap((link, i) => {
          if (!link.name.endsWith("ankle_roll_link")) return [];
          const shade = this.ground.contact(.44);
          shade.scale.y = .72;
          return [{ body: unit.links[i], shade }];
        });
        unit.team = team;
        this.units.set(seat, unit);
      }
      this.batches = rig.map(link => {
        const batch = new T.InstancedMesh(link.geometry, this.materials[link.surface], this.units.size);
        batch.frustumCulled = false;
        batch.castShadow = true;
        batch.receiveShadow = true;
        batch.instanceMatrix.setUsage(T.DynamicDrawUsage);
        this.world.add(batch);
        return batch;
      });
      this.dress();
    }).catch(error => { if (!signal.aborted) this.fail(error); });
  }

  dress() {
    this.finish = this.settings.finish;
    this.batches.forEach((batch, i) => {
      const { name, surface } = this.rig[i];
      let part = surface;
      if (this.finish !== "silver") {
        if (name === "head_pitch_link") part = "visor";
        else if (/(shoulder_pitch|wrist_pitch|ankle_roll)_link$/.test(name)) part = "kit";
        else if (name === "trunk" || /(knee_pitch|hip_yaw|elbow_yaw)_link$/.test(name)) part = "pearl";
        else part = "ink";
      }
      batch.material = this.materials[part];
    });
  }

  // Cull once per robot, then pack each link across all visible robots.
  drawRobots() {
    this.camera.updateMatrixWorld();
    this.frustum.setFromProjectionMatrix(this.viewProjection.multiplyMatrices(
      this.camera.projectionMatrix, this.camera.matrixWorldInverse));
    const kit = this.settings.clubKit;
    if (kit && this.kit !== kit) {
      this.kit = kit;
      this.primary = new T.Color(kit.primaryColor);
      this.trim = new T.Color(kit.secondaryColor);
    }
    for (const batch of this.batches) batch.count = 0;
    for (const { root, links, color, feet, team } of this.units.values()) {
      for (const { body, shade } of feet) {
        shade.visible = root.visible;
        if (!root.visible) continue;
        const p = shade.position.set(.04, 0, -.055).applyMatrix4(body.matrixWorld);
        shade.material.opacity = .9 * Math.exp(-Math.max(p.z, 0) * 15);
        const m = body.matrixWorld.elements;
        shade.rotation.z = Math.atan2(m[1], m[0]);
        p.z = .008;
      }
      if (!root.visible) continue;
      this.bounds.center.copy(root.position);
      if (!this.frustum.intersectsSphere(this.bounds)) continue;
      for (let i = 0; i < links.length; i++) {
        const link = links[i], batch = this.batches[i];
        if (!link.visible) continue;
        if (batch.material === this.materials.kit) batch.setColorAt(batch.count, kit && team === 1
          ? (this.rig[i].name.endsWith("shoulder_pitch_link") ? this.primary : this.trim) : color);
        else if (batch.instanceColor) batch.setColorAt(batch.count, white);
        batch.setMatrixAt(batch.count++, link.matrixWorld);
      }
    }
    for (const batch of this.batches) {
      batch.visible = batch.count > 0;
      batch.instanceMatrix.needsUpdate = true;
      if (batch.instanceColor) batch.instanceColor.needsUpdate = true;
    }
  }

  sightShadows(frame) {
    const own = this.units.get(this.seat);
    if (!this.settings.cone || !own?.root.visible || !frame.ground_polygon?.length) return [];
    const eye = own.head.localToWorld(vec(...this.config.lens.position));
    const reach = 2 * Math.hypot(this.config.field.length, this.config.field.width);
    const shadows = [];
    // Only the filtered player stream contributes; never use hidden poses.
    for (const [seat, unit] of this.units) {
      if (seat === this.seat || !unit.root.visible) continue;
      unit.links.forEach((link, index) => {
        const corners = this.rig[index].bounds.map(p => p.clone().applyMatrix4(link.matrixWorld));
        const hull = linkShadow(eye, corners, reach);
        if (hull.length >= 3) shadows.push(hull);
      });
    }
    return shadows;
  }

  fail(error) {
    console.warn("Arena", error);
    this.detach();
    this.status = "error";
    this.detail = "三维球场连接失败";
    this.change();
  }

  detach() {
    this.abort?.abort();
    cancelAnimationFrame(this.handle);
    this.turfOverlay?.dispose();
    this.turfOverlay = null;
    if (this.world) {
      this.ground?.focus.dispose();
      if (!this.world.environment) this.ground?.reflection.dispose();
      dispose(this.world, this.materials);
    }
    const active = this.rig;
    for (const promise of Object.values(this.rigs)) {
      promise.then(rig => { if (rig !== active) rig.forEach(link => link.geometry.dispose()); }, () => {});
    }
    this.renderer?.dispose();
    this.canvas?.remove();
    this.units.clear();
    this.batches = null;
    this.rigs = {};
    this.level = this.rig = this.renderer = this.world = this.ground = this.materials = this.canvas = null;
    this.frame = this.latest = this.previous = this.lastDraw = this.replay = null;
    this.status = "idle";
    this.frameAt = 0;
    this.heading = 0;
    this.snap = true;
  }

  layout(generation, zoom) {
    this.zoom = zoom;
    this.expected = generation;
    if (this.frame && this.frame.generation !== generation) this.status = "loading";
  }

  bindCamera(signal) {
    if (this.seat) return;
    const c = this.canvas;
    c.addEventListener("pointerdown", e => {
      if (this.mode === "free") c.setPointerCapture(e.pointerId);
    }, { signal });
    c.addEventListener("pointermove", e => {
      if (!c.hasPointerCapture(e.pointerId) || this.mode !== "free") return;
      this.free.yaw -= e.movementX * .008;
      this.free.pitch = clamp(this.free.pitch + e.movementY * .006, .08, 1.54);
      this.playback?.invalidate();
    }, { signal });
    c.addEventListener("wheel", e => {
      if (this.mode !== "free") return;
      e.preventDefault();
      const limit = Math.max(32, 1.5*this.config.field.length);
      this.free.distance = clamp(this.free.distance * Math.exp(e.deltaY * .001), 1.4, limit);
      this.playback?.invalidate();
    }, { passive: false, signal });
  }

  setCamera(mode) {
    this.mode = mode;
    if (this.canvas) this.canvas.style.cursor = mode === "free" ? "grab" : "";
    this.snap = true;
  }

  setTacticalSurface(surface, options) {
    this.turfOverlay?.setSurface(surface, options);
  }

  pickTacticalPoint(clientX, clientY) {
    if (this.status !== "ready" || !this.canvas) return null;
    return tacticalGroundPoint(this.canvas, this.camera, this.config.field, clientX, clientY);
  }

  setSpectatorFocus(seat) {
    if (this.spectatorFocus === seat) return;
    this.spectatorFocus = seat;
    this.snap = true;
  }

  frameCamera(dt) {
    const { camera, frame, mode, settings } = this;
    const { length, width, goal_depth } = this.config.field;
    const self = frame.robots[this.seat ?? this.spectatorFocus];
    const eye = mode === "eye" && this.seat && self;
    const follow = mode === "follow" && self;
    const top = mode === "top";
    const wide = top || mode === "broadcast";
    const orbit = mode === "free";
    const alpha = cameraSmoothingAlpha(dt, settings.smoothing, this.snap || settings.reduced);
    this.snap = false;
    camera.aspect = this.w / this.h;
    camera.far = Math.max(240, 8*length, 3*length / camera.aspect);
    camera.near = wide ? .55 : .035;
    this.world.fog.density = .008 / Math.max(1, length / 22) * (wide ? Math.min(1, camera.aspect) : 1);
    camera.fov = eye ? this.config.lens.fov : 42;
    camera.zoom = this.zoom;
    camera.updateProjectionMatrix();
    if (eye) {
      const head = this.units.get(this.seat).head;
      const lens = this.config.lens;
      const rotation = head.getWorldQuaternion(new T.Quaternion()).multiply(quat(lens.rotation));
      const front = vec(1, 0, 0).applyQuaternion(rotation);
      camera.position.copy(head.localToWorld(vec(...lens.position)));
      camera.up.set(0, 0, 1).applyQuaternion(rotation);
      this.heading = Math.atan2(front.y, front.x) - Math.PI / 2;
      camera.lookAt(front.add(camera.position));
      return;
    }
    camera.up.set(0, 0, 1);
    let yaw = 0, pitch = top ? Math.PI / 2 - .0001 : wide ? 1.04 : settings.angle * Math.PI / 180;
    let distance = settings.distance;
    const ball = frame.ball;
    const focus = vec(0, 0, 0);
    const tangent = Math.tan(camera.fov * Math.PI / 360);
    if (wide) {
      const vertical = length > 50 && camera.aspect < .94;
      if (vertical) {
        yaw = -Math.PI / 2;
        pitch = top ? pitch : 1.28;
      }
      const along = length / 2 + goal_depth + .45, across = width / 2 + .7;
      const [horizontal, depth] = vertical ? [across, along] : [along, across];
      distance = Math.max(horizontal / camera.aspect, depth * Math.sin(pitch), 2.1)
        * 1.08 / tangent + depth * Math.cos(pitch);
    } else if (follow) {
      focus.set(self.x, self.y, .56);
      if (ball && this.seat) {
        // Leave room for the player when looking toward a distant ball on narrow screens.
        const halfView = distance * tangent * Math.min(1, camera.aspect) / camera.zoom;
        const lead = Math.min(1.8, .6 * halfView);
        const separation = Math.hypot(ball.x - self.x, ball.y - self.y);
        focus.lerp(vec(ball.x, ball.y, .45), Math.min(.36, lead / (separation || 1)));
      }
    } else if (ball || (orbit && self)) {
      if (ball) focus.set(ball.x, ball.y, Math.max(.45, ball.z));
      else focus.set(self.x, self.y, .56);
      if (orbit) ({ yaw, pitch, distance } = this.free);
      if (mode === "auto") {
        const danger = Math.abs(ball.x) / (length / 2);
        const action = clamp((danger - .42) * 2, 0, 1);
        // Frame the approach and goal together. A vertical screen looks further downfield.
        const narrow = 1 - T.MathUtils.smoothstep(camera.aspect, .48, 1.35);
        focus.x -= Math.sign(ball.x) * T.MathUtils.smoothstep(danger, .66, 1) * 1.58;
        yaw = -Math.sign(ball.x) * action * (.44 + narrow * .49);
        pitch = .7 - .24 * action;
        distance = (10.8 - 4 * action + narrow * 3) * Math.min(2.5, Math.max(1, length/22));
      }
    }
    this.heading = yaw;
    this.target.lerp(focus, alpha);
    const horizontal = distance * Math.cos(pitch);
    camera.position.set(Math.sin(yaw) * horizontal, -Math.cos(yaw) * horizontal,
      distance * Math.sin(pitch)).add(this.target);
    camera.lookAt(this.target);
  }

  render(now) {
    if (!this.playback) this.handle = requestAnimationFrame(this.render);
    const { settings, budget, renderer, canvas } = this;
    const dt = this.lastDraw == null ? 1000 / settings.fps : now - this.lastDraw;
    if (!this.playback && (document.hidden || dt < 1000 / settings.fps - 1.8)) return;
    this.w = canvas.clientWidth; this.h = canvas.clientHeight;
    if (!this.w || !this.h) return;
    const timeout = this.frameAt ? 3500 : this.startupMs;
    // A Playtest paused on the simulation thread holds its last authoritative pose.
    if (!this.replay && !(this.spectatorPaused && this.latest) && now - (this.frameAt || this.started) > timeout) {
      this.fail("pose timeout");
      return;
    }
    if (!this.rig || !this.latest) return;
    if (this.seat && this.expected !== this.latest.generation) return;
    this.lastDraw = now;
    budget.measure(dt, settings.quality === "auto", settings.fps);
    const ratio = { lite: .78, balanced: 1, high: 1.75, auto: 1.25 * budget.scale }[settings.quality];
    const area = settings.quality === "lite" ? 720000 : settings.quality === "high" ? 4000000 : 2100000;
    const resolution = (settings.resolutionScale ?? 100) / 100;
    const areaLimit = Math.sqrt(area / (this.w * this.h));
    const scale = Math.min(Math.min(devicePixelRatio, ratio, areaLimit) * resolution, areaLimit);
    const w = Math.max(1, Math.round(this.w * scale)), h = Math.max(1, Math.round(this.h * scale));
    if (canvas.width !== w || canvas.height !== h) renderer.setSize(w, h, false);

    const source = this.replay || samplePose(this.previous, this.latest, clamp((now - this.frameAt) / this.interval, 0, 1));
    const robots = {};
    for (const [seat, unit] of this.units) {
      const q = source.poses[seat];
      applyPose(unit, this.rig, q);
      if (!q) continue;
      unit.head.visible = !(seat === this.seat && this.mode === "eye");
      const [, , , a, b, c, d] = q;
      robots[seat] = { ...point(q), name: seat, team_color: this.config.teams[seat] === 1 ? "blue" : "red",
        player_id: this.config.player_numbers[seat], yaw: Math.atan2(2 * (a*d + b*c), 1 - 2 * (c*c + d*d)) };
    }
    const q = source.ball, { ball, ballShadow } = this.ground;
    ball.visible = ballShadow.visible = Boolean(q);
    if (q) {
      ball.position.fromArray(q);
      ball.quaternion.set(q[4], q[5], q[6], q[3]).normalize();
      ballShadow.position.set(q[0], q[1], .01);
      ballShadow.material.opacity = clamp(1.15 - q[2], .12, 1);
    }
    this.frame = { ...source, robots, ball: point(q), shadows: this.sightShadows(source) };
    this.frameCamera(dt);
    this.ground.updateStands(this.camera.position);
    this.drawRobots();
    this.turfOverlay.advance(now, settings.reduced);
    renderer.info.reset();
    const focus = settings.standFocus && settings.quality !== "lite" && this.mode !== "top" && this.mode !== "broadcast";
    this.ground.focus.prepare(renderer, this.camera, focus);
    renderer.render(this.world, this.camera);
    this.status = "ready";
    const perf = document.getElementById("performance");
    if (perf && settings.metrics && (!this.metricAt || now - this.metricAt > 500)) {
      const p95 = document.createElement("span"), details = document.createElement("span");
      p95.textContent = `P95 ${budget.p95.toFixed(1)} ms`;
      details.textContent = `${w}×${h} · ${renderer.info.render.calls} calls`;
      perf.replaceChildren(`${budget.fps || "…"} FPS`, p95, details);
      this.metricAt = now;
    }
    this.change();
  }

  project({ x, y, z = 0 }) {
    const p = vec(x, y, z).project(this.camera);
    return { x: (p.x + 1) * this.w / 2, y: (1 - p.y) * this.h / 2, behind: p.z > 1 || p.z < -1 };
  }

  unproject(x, y, z = 0) {
    if (!this.frame) return null;
    this.ray.setFromCamera({ x: 2 * x / this.w - 1, y: 1 - 2 * y / this.h }, this.camera);
    return this.ray.ray.intersectPlane(new T.Plane(vec(0, 0, 1), -z), vec());
  }

  labels(ctx, collect = false) {
    ctx.save();
    const used = [];
    const jerseys = collect ? new Map() : null;
    const fullPitch = this.config.field.length > 50 && ["top", "broadcast"].includes(this.mode);
    if (this.frame.ball && fullPitch) {
      const p = this.project(this.frame.ball);
      used.push(p);
      ctx.beginPath(); ctx.arc(p.x, p.y, 4.2, 0, 2*Math.PI);
      ctx.fillStyle = "#fff599"; ctx.fill();
      ctx.strokeStyle = "#162928"; ctx.lineWidth = 1.4; ctx.stroke();
    }
    if (!this.settings.numbers) { ctx.restore(); return jerseys; }
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.font = 'bold 12px "Avenir Next",sans-serif';
    for (const player of Object.values(this.frame.robots)) {
      const own = player.name === this.seat;
      if (own && this.mode === "eye") continue;
      const p = this.project(this.units.get(player.name).head.getWorldPosition(vec()).add(vec(0, 0, .19)));
      if (p.behind) continue;
      let x = p.x, y = p.y - 16;
      const collides = () => used.some(q => Math.hypot(q.x - x, q.y - y) < 23);
      const color = own ? "#d8ff72" : player.team_color === "red" ? "#d42942" : "#1460be";
      if (fullPitch) {
        // A column of players on a portrait pitch must not push the last
        // number up the whole touchline. Prefer a nearby label with a leader.
        let placed = false;
        for (const r of [16, 28, 40]) {
          for (const i of [0, 1, -1, 2, -2, 3, -3, 4]) {
            x = p.x + r*Math.sin(i*Math.PI/4);
            y = p.y - r*Math.cos(i*Math.PI/4);
            if (x >= 11 && x <= this.w-11 && y >= 11 && y <= this.h-11 && !collides()) {
              placed = true;
              break;
            }
          }
          if (placed) break;
        }
        if (!placed) continue;
        ctx.beginPath(); ctx.moveTo(p.x, p.y); ctx.lineTo(x, y);
        ctx.strokeStyle = color; ctx.lineWidth = 1.3; ctx.stroke();
      } else {
        while (collides()) y -= 24;
      }
      used.push({ x, y });
      jerseys?.set(player.name, { x, y });
      ctx.fillStyle = color;
      ctx.strokeStyle = "#ffffffce";
      ctx.beginPath(); ctx.arc(x, y, 10, 0, 2 * Math.PI); ctx.fill(); ctx.stroke();
      if (own) {
        ctx.beginPath(); ctx.moveTo(x - 5, y + 10); ctx.lineTo(x, y + 16); ctx.lineTo(x + 5, y + 10); ctx.fill();
      }
      ctx.fillStyle = own ? "#122314" : "white";
      ctx.fillText(player.player_id, x, y + .5);
    }
    ctx.restore();
    return jerseys;
  }
}
