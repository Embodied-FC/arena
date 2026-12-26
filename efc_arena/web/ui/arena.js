import * as T from "/vendor/three/three.module.js";
import { makeStadium, robotPartMaterial } from "./stadium.js";
import { rigUrl } from "./robot-rig.js";
import { tacticalGroundPoint, tacticalTurf } from "./tactical-turf.js";
import { FrameBudget, readPoses, samplePose, cameraSmoothingAlpha } from "./timeline.js";

const vec = (...xyz) => new T.Vector3(...xyz);
const clamp = T.MathUtils.clamp;
const point = q => q && ({ x: q[0], y: q[1], z: q[2] });
const quat = ([w, x, y, z]) => new T.Quaternion(x, y, z, w).normalize();
const yawFromPose = ([, , , w, x, y, z]) => Math.atan2(2 * (w*z + x*y), 1 - 2 * (y*y + z*z));
const white = new T.Color(0xffffff);

function packedGeometry(link) {
  if (!link.index?.length) return null;
  const geometry = new T.BufferGeometry();
  geometry.setAttribute("position", new T.Float32BufferAttribute(link.xyz.map(x => x / 100000), 3));
  if (link.uv) geometry.setAttribute("uv", new T.Float32BufferAttribute(link.uv.map(x => x / 10000), 2));
  geometry.setIndex(link.index);
  geometry.setAttribute("normal", new T.Int8BufferAttribute(link.normal, 3, true));
  return geometry;
}

function primitiveGeometry({ kind, size: [a, b, c], pos, quat: rotation }, lite) {
  const segments = lite ? 12 : 24;
  const rings = lite ? 8 : 16;
  let geometry;
  if (kind === "box") geometry = new T.BoxGeometry(2*a, 2*b, 2*c);
  else if (kind === "sphere") geometry = new T.SphereGeometry(a, segments, rings);
  else if (kind === "ellipsoid") geometry = new T.SphereGeometry(1, segments, rings).scale(a, b, c);
  else if (kind === "cylinder") geometry = new T.CylinderGeometry(a, a, 2*b, segments).rotateX(Math.PI/2);
  else if (kind === "capsule") geometry = new T.CapsuleGeometry(a, 2*b, rings / 2, segments).rotateX(Math.PI/2);
  else throw Error(`Unknown robot primitive ${kind}`);
  return geometry.applyQuaternion(quat(rotation)).translate(...pos);
}

function prepareRig(parts, lite) {
  if (!parts.length || parts[0].parent !== -1 || parts.some((link, i) => i && (link.parent < 0 || link.parent >= i))) {
    throw Error("Invalid robot hierarchy");
  }
  const reach = [], rest = [];
  let radius = 0, top = 0;
  const links = parts.map((link, i) => {
    const geometry = link.geometry || (link.primitive ? primitiveGeometry(link.primitive, lite) : packedGeometry(link));
    const pos = vec(...link.pos), bind = quat(link.quat);
    const axis = vec(...link.axis), pivot = vec(...(link.pivot || [0, 0, 0]));
    const offset = pivot.clone().applyQuaternion(bind).add(pos);
    const slide = axis.clone().applyQuaternion(bind);
    const motion = link.motion ?? (link.joint == null ? null : "hinge");
    reach[i] = i ? reach[link.parent] + pos.length() + 2 * pivot.length() : 0;
    rest[i] = new T.Matrix4().compose(i ? pos : vec(), i ? bind : new T.Quaternion(), vec(1, 1, 1));
    if (i) rest[i].premultiply(rest[link.parent]);
    if (geometry) {
      geometry.computeBoundingBox();
      const { min, max } = geometry.boundingBox;
      for (let n = 0; n < 8; n++) {
        const p = vec(n & 1 ? max.x : min.x, n & 2 ? max.y : min.y, n & 4 ? max.z : min.z);
        radius = Math.max(radius, reach[i] + p.length());
        top = Math.max(top, p.clone().applyMatrix4(rest[i]).z);
      }
    }
    const contact = link.contact ? vec(...link.contact) : link.role === "foot" && geometry
      ? geometry.boundingBox.getCenter(vec()).setZ(geometry.boundingBox.min.z) : null;
    return { ...link, geometry, pos, bind, axis, pivot, offset, slide, motion, contact };
  });
  return { links, radius: Math.max(radius, .25), top };
}

function snapshotRig() {
  // Position and heading marker for a match feed that has no measured joints.
  const geometry = new T.ConeGeometry(.28, .79, 3);
  geometry.rotateZ(-Math.PI / 2).translate(.06, 0, .18);
  return prepareRig([{ name: "marker", parent: -1,
    material: { rgba: [1, 1, 1, 1], roughness: .29, metalness: .20, team_color: true },
    pos: [0, 0, 0], quat: [1, 0, 0, 0], axis: [0, 0, 1], geometry }]);
}

function makeRobot(rig, lens, color, ground) {
  const links = rig.links.map(link => {
    const body = new T.Object3D();
    body.position.copy(link.pos);
    body.quaternion.copy(link.bind);
    return body;
  });
  rig.links.forEach(({ parent }, i) => links[parent]?.add(links[i]));
  const root = links[0], headIndex = rig.links.findIndex(link => link.role === "head");
  const cameraIndex = lens?.body != null ? rig.links.findIndex(link => link.name === lens.body) : headIndex;
  const cameraBody = lens && links[cameraIndex];
  const cameraParts = new Set();
  if (cameraBody) {
    const name = rig.links[cameraIndex].name;
    rig.links.forEach((link, i) => {
      if (i === cameraIndex || link.owner === name) cameraParts.add(i);
    });
  }
  const head = links[headIndex] || new T.Object3D();
  if (headIndex < 0) {
    head.position.z = rig.top;
    root.add(head);
  }
  const shadow = ground.contact?.(clamp(rig.radius, .55, 1.55));
  root.visible = false;
  if (shadow) {
    shadow.visible = false;
    shadow.material.opacity = .2;
  }
  const feet = rig.links.flatMap(({ contact }, i) => {
    if (!contact || !ground.contact) return [];
    const shade = ground.contact(.44);
    shade.visible = false;
    shade.scale.y = .72;
    return [{ body: links[i], shade, contact }];
  });
  return { links, root, head, shadow, feet, cameraBody, cameraParts, lens,
    lensPosition: lens && vec(...lens.position), lensRotation: lens && quat(lens.rotation),
    color: new T.Color(color), radius: rig.radius };
}

function applyPose(unit, rig, q, snapshot) {
  const { root, links, shadow } = unit;
  root.visible = Boolean(q);
  if (shadow) shadow.visible = root.visible;
  if (!q) return;
  if (snapshot) {
    root.position.set(q.x, q.y, 0);
    root.rotation.set(0, 0, q.yaw ?? 0);
  } else {
    root.position.fromArray(q);
    root.quaternion.set(q[4], q[5], q[6], q[3]).normalize();
  }
  if (shadow) shadow.position.set(root.position.x, root.position.y, .009);
  unit.radius = rig.radius;
  for (let i = 1; i < links.length; i++) {
    const { axis, bind, joint, motion, offset, pivot, pos, slide, ref = 0 } = rig.links[i];
    if (!motion) continue;
    const body = links[i], at = 7 + joint;
    if (motion === "slide") {
      const distance = (q[at] ?? ref) - ref;
      body.position.copy(pos).addScaledVector(slide, distance);
      unit.radius += Math.abs(distance);
      continue;
    }
    if (motion === "ball") {
      body.quaternion.set(q[at+1] ?? 0, q[at+2] ?? 0, q[at+3] ?? 0, q[at] ?? 1).normalize();
    } else body.quaternion.setFromAxisAngle(axis, (q[at] ?? ref) - ref);
    body.quaternion.premultiply(bind);
    body.position.copy(pivot).applyQuaternion(body.quaternion).negate().add(offset);
  }
  root.updateMatrixWorld();
}

function removeRigGroups(groups) {
  for (const { batches, units } of groups.values()) {
    for (const batch of batches) {
      if (!batch) continue;
      batch.removeFromParent();
      batch.geometry.dispose();
      batch.dispose();
    }
    for (const { shadow, feet } of units) {
      for (const marker of [shadow, ...feet.map(({ shade }) => shade)].filter(Boolean)) {
        marker.removeFromParent();
        marker.geometry.dispose();
        marker.material.dispose();
      }
    }
  }
  groups.clear();
}

function dispose(world, materials) {
  const items = new Set(materials);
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

// Shared field and articulated bodies. Pose acquisition, cameras and display
// effects belong to the caller (live/replay viewer or trusted RGB-D renderer).
export class ArenaModels {
  constructor(world, ground, manager) {
    Object.assign(this, { world, ground, manager });
    this.frustum = new T.Frustum();
    this.bounds = new T.Sphere(vec());
    this.viewProjection = new T.Matrix4();
    this.partMaterials = new Map();
    this.units = new Map();
  }

  configure(loaded, config, { lite, snapshot = false, finish = "silver" }) {
    Object.assign(this, { lite, snapshot });
    if (this.rig) removeRigGroups(this.rig);
    this.units.clear();
    this.rig = new Map();
    const poseQuaternions = {};
    this.hasAlternateFinish = false;
    for (const { roster, parts, id } of loaded) {
      const rig = parts ? prepareRig(parts, this.lite) : snapshotRig();
      const ballOffsets = rig.links.filter(link => link.motion === "ball").map(link => 7 + link.joint);
      const units = [];
      for (const [robotId, team] of roster) {
        const lens = config.lenses?.[robotId] ?? (!config.rigs ? config.lens : null);
        const unit = makeRobot(rig, lens, team === 1 ? 0x125fda : 0xce163c, this.ground);
        Object.assign(unit, { team, rig });
        units.push(unit);
        this.units.set(robotId, unit);
        if (ballOffsets.length) poseQuaternions[robotId] = ballOffsets;
      }
      const batches = rig.links.map(link => {
        if (!link.geometry) return null;
        if (link.alternate_material) this.hasAlternateFinish = true;
        const batch = new T.InstancedMesh(link.geometry, this.partMaterial(link.material ?? link, id), units.length);
        batch.count = 0;
        batch.visible = false;
        batch.frustumCulled = false;
        batch.castShadow = !snapshot;
        batch.receiveShadow = true;
        batch.instanceMatrix.setUsage(T.DynamicDrawUsage);
        this.world.add(batch);
        return batch;
      });
      this.rig.set(rig, { batches, units, id });
    }
    this.poseQuaternions = poseQuaternions;
    this.dress(finish);
  }

  poseRobot(unit, pose) {
    applyPose(unit, unit.rig, pose, this.snapshot);
  }

  poseBall(q) {
    const { ball, ballShadow } = this.ground;
    ball.visible = Boolean(q);
    if (ballShadow) ballShadow.visible = ball.visible;
    if (q) {
      ball.position.fromArray(q);
      if (this.snapshot) ball.quaternion.identity();
      else ball.quaternion.set(q[4], q[5], q[6], q[3]).normalize();
      if (ballShadow) {
        ballShadow.position.set(q[0], q[1], .01);
        ballShadow.material.opacity = clamp(1.15 - q[2], .12, 1);
      }
    }
  }

  dress(finish) {
    this.finish = finish;
    for (const [{ links }, { batches, id }] of this.rig) {
      batches.forEach((batch, i) => {
        if (!batch) return;
        const link = links[i];
        const part = (this.finish === "pearl" && link.alternate_material) || link.material || link;
        batch.material = this.partMaterial(part, id);
        batch.userData.teamColor = part.team_color === true;
      });
    }
  }

  partMaterial(part, id) {
    const { texture, orm, rgba, roughness, metalness, lite_metalness } = part;
    const { lite } = this;
    const key = JSON.stringify([id, texture, orm, rgba, roughness, metalness, lite_metalness, lite]);
    if (!this.partMaterials.has(key)) this.partMaterials.set(key, robotPartMaterial(part, lite, id, this.manager));
    return this.partMaterials.get(key);
  }

  // Cull once per robot, then pack each link across all visible robots.
  drawRobots(camera) {
    camera.updateMatrixWorld();
    this.frustum.setFromProjectionMatrix(this.viewProjection.multiplyMatrices(
      camera.projectionMatrix, camera.matrixWorldInverse));
    for (const { batches, units } of this.rig.values()) {
      for (const batch of batches) if (batch) batch.count = 0;
      for (const { root, links, color, feet, radius, hidden } of units) {
        for (const { body, shade, contact } of feet) {
          shade.visible = root.visible;
          if (!root.visible) continue;
          const p = shade.position.copy(contact).applyMatrix4(body.matrixWorld);
          shade.material.opacity = .9 * Math.exp(-Math.max(p.z, 0) * 15);
          const m = body.matrixWorld.elements;
          shade.rotation.z = Math.atan2(m[1], m[0]);
          p.z = .008;
        }
        if (!root.visible) continue;
        this.bounds.center.copy(root.position);
        this.bounds.radius = radius;
        if (!this.frustum.intersectsSphere(this.bounds)) continue;
        for (let i = 0; i < links.length; i++) {
          const batch = batches[i];
          if (!batch || hidden?.has(i)) continue;
          if (batch.userData.teamColor) batch.setColorAt(batch.count, color);
          else if (batch.instanceColor) batch.setColorAt(batch.count, white);
          batch.setMatrixAt(batch.count++, links[i].matrixWorld);
        }
      }
      for (const batch of batches) {
        if (!batch) continue;
        batch.visible = batch.count > 0;
        batch.instanceMatrix.needsUpdate = true;
        if (batch.instanceColor) batch.instanceColor.needsUpdate = true;
      }
    }
  }

}

// Keep MuJoCo's Z-up frame throughout, including picking and HUD projection.
export class Arena {
  constructor(host, change, settings) {
    Object.assign(this, { host, change, settings, status: "idle", frameAt: 0 });
    this.budget = new FrameBudget();
    this.camera = new T.PerspectiveCamera(45, 1, .035, 240);
    this.camera.up.set(0, 0, 1);
    this.target = vec();
    this.ray = new T.Raycaster();
    this.free = { yaw: 0, pitch: .48, distance: 8 };
    this.assets = new Map();
    this.render = this.render.bind(this);
  }

  get hasAlternateFinish() { return Boolean(this.models?.hasAlternateFinish); }
  get rig() { return this.models?.rig; }
  get units() { return this.models?.units; }

  async attach(token, config, playback = null, { poseSource, onPose, startupMs, snapshot = false } = {}) {
    this.detach();
    this.playback = playback;
    this.snapshot = snapshot;
    this.abort = new AbortController();
    const { signal } = this.abort;
    this.status = "loading";
    this.budget = new FrameBudget();
    this.detail = "";
    this.config = config;
    this.rigHeaders = token ? { Authorization: `Bearer ${token}` } : undefined;
    this.startupMs = startupMs ?? (config.field.length > 50 ? 30000 : 3500);
    this.mode = "broadcast";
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
      this.models = new ArenaModels(this.world, this.ground);
      const models = this.configure();
      this.bindCamera(signal);
      this.started = performance.now();
      // An archive owns its own clock. Never subscribe it to live match poses.
      if (playback) {
        await models;
        return;
      }
      this.handle = requestAnimationFrame(this.render);
      const receive = frame => {
        if (signal.aborted) return;
        const now = performance.now();
        this.interval = clamp(now - this.frameAt, 16, 55);
        this.previous = this.latest;
        this.latest = frame;
        this.frameAt = now;
        onPose?.(frame);
      };
      if (poseSource) await poseSource(signal, receive);
      else await readPoses(token, signal, receive);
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
      if (this.models.rig && this.models.finish !== finish) this.models.dress(finish);
      return this.loadingRig;
    }
    this.level = level;
    const { signal } = this.abort;
    const load = this.loadRigs(this.snapshot ? null : level, signal).then(loaded => {
      if (signal.aborted || this.loadingRig !== load) return;
      this.models.configure(loaded, this.config, { lite, snapshot: this.snapshot, finish: this.settings.finish });
      this.playback?.invalidate();
    }).catch(error => { if (!signal.aborted && this.loadingRig === load) this.fail(error); });
    this.loadingRig = load;
    return load;
  }

  async loadRigs(level, signal) {
    const roster = Object.entries(this.config.teams);
    if (level === null) return [{ roster, parts: null }];
    const byUrl = new Map();
    // The previous archive format had a single implicit rig.
    const legacy = !this.config.rigs && Boolean(this.playback);
    for (const [robotId, team] of roster) {
      const id = this.config.rigs?.[robotId];
      const url = rigUrl(id, level, legacy);
      if (!url) throw Error(`No rig for ${robotId}`);
      if (!byUrl.has(url)) byUrl.set(url, { id, roster: [] });
      byUrl.get(url).roster.push([robotId, team]);
    }
    const read = this.playback?.readRig ?? fetch;
    const assets = this.assets;
    return Promise.all(Array.from(byUrl, async ([url, { id, roster }]) => {
      if (!assets.has(url)) assets.set(url, read(url, {
        signal, headers: this.rigHeaders, redirect: "error",
      }).then(response => {
        if (!response.ok) throw Error(`Robot rig ${response.status}: ${url}`);
        return response.json();
      }).catch(error => {
        assets.delete(url);
        throw error;
      }));
      return { id, roster, parts: await assets.get(url) };
    }));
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
      dispose(this.world, this.models?.partMaterials.values() ?? []);
    }
    this.renderer?.dispose();
    this.canvas?.remove();
    this.assets = new Map();
    this.loadingRig = this.rigHeaders = null;
    this.level = this.models = this.renderer = this.world = this.ground = this.canvas = null;
    this.frame = this.latest = this.previous = this.lastDraw = this.replay = this.inspectionPose = null;
    this.status = "idle";
    this.frameAt = 0;
    this.snap = true;
  }

  bindCamera(signal) {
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

  setSpectatorFocus(robotId) {
    if (this.spectatorFocus === robotId) return;
    this.spectatorFocus = robotId;
    this.snap = true;
  }

  frameCamera(dt) {
    const { camera, frame, mode, settings } = this;
    const { length, width, goal_depth } = this.config.field;
    const self = frame.robots[this.robotId ?? this.spectatorFocus];
    const own = this.models.units.get(this.robotId);
    const eye = mode === "eye" && self && own?.cameraBody;
    const follow = (mode === "follow" || (mode === "eye" && !eye)) && self;
    const top = mode === "top";
    const wide = top || mode === "broadcast";
    const orbit = mode === "free";
    const alpha = cameraSmoothingAlpha(dt, settings.smoothing, this.snap || settings.reduced);
    this.snap = false;
    camera.aspect = this.w / this.h;
    camera.far = Math.max(240, 8*length, 3*length / camera.aspect);
    camera.near = wide ? .55 : .035;
    this.world.fog.density = .008 / Math.max(1, length / 22) * (wide ? Math.min(1, camera.aspect) : 1);
    camera.fov = eye ? own.lens.fov : 42;
    camera.updateProjectionMatrix();
    if (eye) {
      const rotation = eye.getWorldQuaternion(new T.Quaternion()).multiply(own.lensRotation);
      const front = vec(1, 0, 0).applyQuaternion(rotation);
      camera.position.copy(eye.localToWorld(own.lensPosition.clone()));
      camera.up.set(0, 0, 1).applyQuaternion(rotation);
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
      if (ball && this.robotId) {
        // Leave room for the player when looking toward a distant ball on narrow screens.
        const halfView = distance * tangent * Math.min(1, camera.aspect);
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
    if (!this.models.rig || !this.latest) return;
    this.lastDraw = now;
    budget.measure(dt, settings.quality === "auto", settings.fps);
    const ratio = { lite: .78, balanced: 1, high: 1.75, auto: 1.25 * budget.scale }[settings.quality];
    const area = settings.quality === "lite" ? 720000 : settings.quality === "high" ? 4000000 : 2100000;
    const resolution = (settings.resolutionScale ?? 100) / 100;
    const areaLimit = Math.sqrt(area / (this.w * this.h));
    const scale = Math.min(Math.min(devicePixelRatio, ratio, areaLimit) * resolution, areaLimit);
    const w = Math.max(1, Math.round(this.w * scale)), h = Math.max(1, Math.round(this.h * scale));
    if (canvas.width !== w || canvas.height !== h) renderer.setSize(w, h, false);

    // Inspection holds one authoritative pose, while live poses still feed
    // the instant replay history and the camera remains interactive.
    const source = this.replay || this.inspectionPose || (this.snapshot ? this.latest : samplePose(this.previous, this.latest,
      clamp((now - this.frameAt) / this.interval, 0, 1), this.models.poseQuaternions));
    const robots = {};
    for (const [robotId, unit] of this.models.units) {
      const q = this.snapshot ? source.robots[robotId] : source.poses[robotId];
      this.models.poseRobot(unit, q);
      if (!q) continue;
      unit.hidden = robotId === this.robotId && this.mode === "eye" ? unit.cameraParts : null;
      const body = this.snapshot ? q : { ...point(q), yaw: yawFromPose(q) };
      robots[robotId] = { ...body, name: robotId, team_color: unit.team === 1 ? "blue" : "red",
        player_id: this.config.player_numbers[robotId] };
    }
    this.models.poseBall(source.ball);
    this.frame = { ...source, robots, ball: point(source.ball) };
    this.frameCamera(dt);
    this.ground.updateStands(this.camera.position);
    this.models.drawRobots(this.camera);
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
      const own = player.name === this.robotId;
      const unit = this.models.units.get(player.name);
      if (own && this.mode === "eye" && unit.cameraBody) continue;
      const p = this.project(unit.head.getWorldPosition(vec()).add(vec(0, 0, .19)));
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
