// Screen overlays and the tactical radar use the active renderer's projection.
export const DEFAULT_FIELD = { length: 22, width: 14, goal_width: 2.6 };
const TAU = Math.PI * 2,
  clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
function path(ctx, pts, close = true) {
  if (!pts.length) return;
  ctx.beginPath();
  ctx.moveTo(...pts[0]);
  for (let i = 1; i < pts.length; i++) ctx.lineTo(...pts[i]);
  if (close) ctx.closePath();
}
function shape(ctx, pts, fill, stroke = null, width = 1) {
  if (!pts.length) return;
  path(ctx, pts, !!fill);
  if (fill) {
    ctx.fillStyle = fill;
    ctx.fill();
  }
  if (stroke) {
    ctx.lineWidth = width;
    ctx.strokeStyle = stroke;
    ctx.stroke();
  }
}
function ellipse(ctx, x, y, rx, ry, color) {
  ctx.beginPath();
  ctx.ellipse(x, y, Math.max(0.1, rx), Math.max(0.1, ry), 0, 0, TAU);
  ctx.fillStyle = color;
  ctx.fill();
}
const valid = (p) => p && Number.isFinite(p.x) && Number.isFinite(p.y);
export function visiblePlayers(v) {
  return Array.isArray(v?.players)
    ? v.players.filter((p) => valid(p) && p.name !== v.self?.name)
    : [];
}
export function visibleBall(v) {
  return valid(v?.ball) && v.ball.visible !== false ? v.ball : null;
}
const corners = (x0, y0, x1, y1, z = 0) => [
  [x0, y0, z],
  [x1, y0, z],
  [x1, y1, z],
  [x0, y1, z],
];
const ring = (x, y, r, z = 0, n = 72) =>
  Array.from({ length: n + 1 }, (_, i) => [
    x + r * Math.cos((i * TAU) / n),
    y + r * Math.sin((i * TAU) / n),
    z,
  ]);
export function castVector(a, b, radius) {
  const dx = b.x - a.x,
    dy = b.y - a.y,
    dist = Math.hypot(dx, dy),
    power = clamp(dist / radius, 0, 1),
    angle = Math.atan2(dy, dx);
  return {
    angle,
    power,
    x: a.x + Math.cos(angle) * power * radius,
    y: a.y + Math.sin(angle) * power * radius,
  };
}
export function getCone(view) {
  const cam = view?.camera,
    s = view?.self;
  if (!valid(s) || !cam) return [];
  if (Array.isArray(cam.ground_polygon))
    return cam.ground_polygon.filter(
      (p) => Array.isArray(p) && Number.isFinite(p[0]) && Number.isFinite(p[1]),
    );
  if (
    !Number.isFinite(cam.yaw) ||
    !Number.isFinite(cam.hfov) ||
    !Number.isFinite(cam.range) ||
    cam.range <= 0
  )
    return [];
  const ox = Number.isFinite(cam.x) ? cam.x : s.x,
    oy = Number.isFinite(cam.y) ? cam.y : s.y,
    pts = [[ox, oy]],
    span = Math.min(TAU, Math.abs(cam.hfov));
  for (let i = 0; i <= 48; i++) {
    const a = cam.yaw + span * (i / 48 - 0.5);
    pts.push([ox + Math.cos(a) * cam.range, oy + Math.sin(a) * cam.range]);
  }
  return pts;
}
function clipGround(points, planes) {
  for (const [nx, ny, offset] of planes) {
    const out = [];
    if (!points.length) break;
    let a = points.at(-1),
      da = nx * a[0] + ny * a[1] + offset;
    for (const b of points) {
      const db = nx * b[0] + ny * b[1] + offset;
      if (da < 0 !== db < 0) {
        const f = da / (da - db);
        out.push([a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f]);
      }
      if (db >= 0) out.push(b);
      a = b;
      da = db;
    }
    points = out;
  }
  return points;
}
export function cutBounds(points, L, W) {
  return clipGround(points, [[-1, 0, L / 2], [1, 0, L / 2], [0, -1, W / 2], [0, 1, W / 2]]);
}
export function clipGroundToFrustum(points, planes) {
  // Clip on the z=0 plane before perspective division can flip points behind the camera.
  return clipGround(points, planes.map(({ normal, constant }) => [normal.x, normal.y, constant]));
}

export function drawOcclusions(g, cone, shadows, project, planes) {
  if (!shadows?.length || !cone || cone.length < 3) return;
  const clip = polygon => planes ? clipGroundToFrustum(polygon, planes) : polygon;
  const bounds = clip(cone);
  if (bounds.length < 3) return;
  g.save();
  path(g, bounds.map(([x, y]) => project(x, y)));
  g.clip();
  // All hulls wind the same way. One nonzero fill avoids seams and dark
  // double exposure where multiple links or players block the same ray.
  g.beginPath();
  for (const hull of shadows) {
    const polygon = clip(hull);
    if (polygon.length < 3) continue;
    polygon.forEach(([x, y], i) => g[i ? "lineTo" : "moveTo"](...project(x, y)));
    g.closePath();
  }
  g.fillStyle = "#06182262";
  g.fill();
  g.restore();
}
export class Pitch {
  constructor(canvas, radar) {
    this.canvas = canvas;
    this.radar = radar;
    this.ctx = canvas.getContext("2d");
    this.rc = radar.getContext("2d");
    this.field = { ...DEFAULT_FIELD };
    this.cam = { x: 0, y: 0 };
    this.follow = true;
    this.scale = 1;
    this.w = 1;
    this.h = 1;
    this.previous = 0;
    this.ballAt = null;
    this.aim = null;
    this.marker = null;
    this.state = null;
    this.poses = new Map();
    this.resize();
    this.ro = new ResizeObserver(() => this.resize());
    this.ro.observe(canvas);
    this.ro.observe(radar);
  }
  resize() {
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    for (const canv of [this.canvas, this.radar]) {
      const r = canv.getBoundingClientRect();
      canv.width = Math.max(1, Math.round(r.width * dpr));
      canv.height = Math.max(1, Math.round(r.height * dpr));
      canv.getContext("2d").setTransform(dpr, 0, 0, dpr, 0, 0);
      if (canv === this.canvas) {
        this.w = r.width;
        this.h = r.height;
      } else {
        this.rw = r.width;
        this.rh = r.height;
      }
    }
    this.dpr = dpr;
  }
  update(state) {
    this.state = state;
    this.field = { ...DEFAULT_FIELD, ...state.field };
    if (!state.ready) {
      this.poses.clear();
      this.ballAt = null;
      return;
    }
    const view = state.view ?? {};
    // Positions in the HUD already belong to a rendered Studio frame. Filtering
    // them through a second interpolation would move hit targets off the mesh.
    this.poses.clear();
    for (const p of [view.self, ...visiblePlayers(view)].filter(valid))
      this.poses.set(p.name ?? "self", p);
    this.ballAt = visibleBall(view);
  }
  ballHit(px, py) {
    const b = this.ballAt;
    if (!b || !visibleBall(this.state?.view)) return false;
    const [x, y] = this.project(b.x, b.y, b.z ?? 0.11);
    return Math.hypot(px - x, py - y) <= clamp(this.scale * 0.33, 15, 30);
  }
  markerAt(x, y, kind) {
    this.marker = { x, y, kind, time: performance.now() };
  }
  poly(pts, fill, stroke = null, width = 1) {
    shape(
      this.ctx,
      pts.map(([x, y, z = 0]) => this.project(x, y, z)),
      fill,
      stroke,
      width,
    );
  }
  segment(pts, stroke, width = 1) {
    this.poly(pts, null, stroke, width);
  }
  tick(timestamp) {
    if (this.renderStatus !== "ready") {
      this.ctx.clearRect(0, 0, this.w, this.h);
      this.rc.clearRect(0, 0, this.rw, this.rh);
      this.previous = timestamp;
      return;
    }
    const dt = Math.min(
      0.08,
      (timestamp - (this.previous || timestamp)) / 1000,
    );
    this.previous = timestamp;
    const v = this.state?.view || {},
      L = this.field.length,
      W = this.field.width,
      s = this.poses.get(v.self?.name ?? "self");
    let tx = 0,
      ty = 0;
    if (this.follow && s) {
      const b = this.ballAt;
      tx = clamp(
        s.x * 0.78 + (b ? clamp(b.x - s.x, -3, 3) * 0.16 : 0),
        -L * 0.33,
        L * 0.33,
      );
      ty = clamp(
        s.y * 0.75 + (b ? clamp(b.y - s.y, -2, 2) * 0.15 : 0),
        -W * 0.27,
        W * 0.27,
      );
    }
    const ease = 1 - Math.exp(-dt * 3.5);
    this.cam.x += (tx - this.cam.x) * ease;
    this.cam.y += (ty - this.cam.y) * ease;
    const fit = Math.min(this.w / (L + 4.3), this.h / ((W + 4.4) * 0.67)),
      zoom =
        this.follow && s
          ? this.w >= this.h
            ? 1.42
            : Math.max(2.65, Math.min(3.3, (this.h / this.w) * 1.5))
          : 1,
      desired = fit * zoom;
    this.scale =
      this.scale === 1 ? desired : this.scale + (desired - this.scale) * ease;
    this.castRadius = clamp(L * 0.145, 2.0, 3.15);
    this.draw(timestamp, v);
    this.drawRadar(v);
  }
  target(t) {
    if (this.marker && !drawTargetMarker(this.ctx, this.project.bind(this), this.marker, t))
      this.marker = null;
  }
  drawAim(a) {
    drawShotAim(this.ctx, this.project.bind(this), a, this.castRadius);
  }
  drawRadar(v) {
    drawTacticalRadar(this.rc, this.rw, this.rh, this.field, v);
  }
}

export function drawTargetMarker(c, project, m, t, scale = 1) {
    const age = (t - m.time) / 1000;
    if (age > 2.15) return false;
    const segment = (points, color, width) =>
      shape(c, points.map(([x, y, z]) => project(x, y, z)), null, color, width);
    const d = clamp(age / 0.38, 0, 1),
      a = Math.min(1, (2.15 - age) * 2.5);
    c.save();
    c.globalAlpha = a;
    const color = m.kind === "shoot" ? "#f8c078" : "#e1fa93";
    segment(ring(m.x, m.y, scale * (0.15 + d * 0.24)), color, 1.7);
    for (const off of [0, Math.PI / 2, Math.PI, 1.5 * Math.PI])
      segment(
        [
          [m.x + Math.cos(off) * 0.57 * scale, m.y + Math.sin(off) * 0.57 * scale],
          [m.x + Math.cos(off) * 0.44 * scale, m.y + Math.sin(off) * 0.44 * scale],
        ],
        color,
        2,
      );
    c.restore();
    return true;
}

export function drawShotAim(g, project, a, r) {
    const poly = (points, fill, stroke, width) =>
      shape(g, points.map(([x, y, z]) => project(x, y, z)), fill, stroke, width);
    const segment = (points, stroke, width) => poly(points, null, stroke, width);
    const from = a.origin,
      to = castVector(from, a.cursor, r),
      ang = to.angle;
    poly(ring(from.x, from.y, r), "rgba(199,239,103,.10)");
    segment(ring(from.x, from.y, r), "#d8fa81e6", 2);
    g.setLineDash([3, 7]);
    segment(ring(from.x, from.y, r * 0.5), "#daec8b79", 1);
    g.setLineDash([]);
    for (let i = 0; i < 32; i++) {
      const a = (i * TAU) / 32;
      segment(
        [
          [from.x + Math.cos(a) * r, from.y + Math.sin(a) * r],
          [
            from.x + Math.cos(a) * (r - 0.065),
            from.y + Math.sin(a) * (r - 0.065),
          ],
        ],
        "#e8f9a2",
        1,
      );
    }
    if (to.power > 0.035) {
      const ex = to.x,
        ey = to.y,
        h = Math.min(0.24, to.power * r * 0.6),
        w = h * 0.65,
        ux = Math.cos(ang),
        uy = Math.sin(ang);
      const z = from.z ?? 0.025;
      segment(
        [
          [from.x, from.y, z],
          [ex, ey, z],
        ],
        "#edfa8e",
        3,
      );
      poly(
        [
          [ex, ey, z],
          [ex - ux * h - uy * w, ey - uy * h + ux * w, z],
          [ex - ux * h + uy * w, ey - uy * h - ux * w, z],
        ],
        "#fffbb4",
      );
    }
}

export function drawDriveRing(ctx, project, p, radius, vectors) {
  const z = 0.018;
  const ground = (x, y) => project(p.x + x, p.y + y, z);
  const outline = ring(p.x, p.y, radius, z, 32).map(point => project(...point));
  const green = "#e5f492", amber = "#ffc484";
  ctx.save();
  shape(ctx, outline, vectors ? "#10201988" : null, green, 1.35);
  const overlap = vectors?.left?.power && vectors?.right?.power &&
    Math.cos(vectors.left.heading - vectors.right.heading) > 0.96;
  for (const [stick, color, dashed] of [[vectors?.left, green, false], [vectors?.right, amber, true]]) {
    if (!stick?.power) continue;
    const length = radius * 0.92 * stick.power;
    const ux = Math.cos(stick.heading), uy = Math.sin(stick.heading);
    const offset = overlap ? radius * (dashed ? 0.13 : -0.13) : 0;
    const arrow = (x, y) => ground(x - uy * offset, y + ux * offset);
    const tip = arrow(ux * length, uy * length);
    const stem = [arrow(0, 0), tip];
    if (dashed) ctx.setLineDash([2.5, 2.5]);
    shape(ctx, stem, null, "#102019", 4);
    shape(ctx, stem, null, color, 2);
    ctx.setLineDash([]);
    const h = Math.min(radius * 0.23, length * 0.75), w = h * 0.63;
    shape(ctx, [tip, arrow(ux * (length - h) - uy * w, uy * (length - h) + ux * w),
      arrow(ux * (length - h) + uy * w, uy * (length - h) - ux * w)], color, "#102019", 1);
  }
  ctx.restore();
}

export function drawTacticalRadar(g, w, h, field, v) {
    if (!w || !h) return;
    g.clearRect(0, 0, w, h);
    const L = field.length,
      W = field.width,
      k = Math.min((w - 6) / L, (h - 4) / W);
    const pt = (x, y) => [w * 0.5 + x * k, h * 0.5 - y * k],
      c = corners(-L / 2, -W / 2, L / 2, W / 2).map(([x, y]) => pt(x, y));
    shape(g, [...c, c[0]], "#284938", "#71926d", 1);
    shape(g, [pt(0, -W / 2), pt(0, W / 2)], null, "#698465", 0.7);
    shape(
      g,
      ring(0, 0, field.circle_radius ?? W * 0.11).map(([x, y]) => pt(x, y)),
      null,
      "#698465",
      0.7,
    );
    for (const side of [-1, 1]) {
      const goal = side * L / 2;
      const box = field.penalty_area_width / 2;
      if (box) {
        shape(g, corners(goal, -box, goal - side * field.penalty_area_length, box)
          .map(([x, y]) => pt(x, y)), null, "#86a692", .8);
      }
      shape(g, [pt(goal, -field.goal_width / 2), pt(goal, field.goal_width / 2)],
        null, side < 0 ? "#8ac4ff" : "#ffa09a", 2);
    }
    const cone = cutBounds(getCone(v), L, W);
    shape(
      g,
      cone.map((p) => pt(...p)),
      "#a6ca613a",
    );
    drawOcclusions(g, cone, v.shadows, pt);
    for (const p of visiblePlayers(v)) {
      const [x, y] = pt(p.x, p.y);
      ellipse(
        g,
        x,
        y,
        2,
        2,
        (p.team_color === "blue" || p.team_id === 1) ? "#8ac4ff" : "#ffa09a",
      );
    }
    if (valid(v.self)) {
      const [x, y] = pt(v.self.x, v.self.y);
      ellipse(g, x, y, 3.4, 3.4, "#1c372d");
      ellipse(g, x, y, 2.5, 2.5, "#d5fa7c");
    }
    const b = visibleBall(v);
    if (b) {
      const [x, y] = pt(b.x, b.y);
      ellipse(g, x, y, 1.8, 1.8, "#fff9db");
    }
}
