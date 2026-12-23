// Tile the existing Studio camera into the player viewport. The overlay and
// inverse projection use the framebuffer rectangle reported by Studio.
const BAR = 32;
const FOV = Math.tan(Math.PI / 8);
const S = Math.sin(62 * Math.PI / 180), C = Math.cos(62 * Math.PI / 180);
const clamp = (x, lo, hi) => Math.max(lo, Math.min(hi, x));

export function zoomByWheel(zoom, delta, mode) {
  const pixels = delta * (mode === 1 ? 16 : mode === 2 ? 240 : 1);
  return clamp(zoom * Math.exp(-clamp(pixels, -240, 240) * 0.0018), 0.72, 2.35);
}

export const zoomFollowWeight = magnification => clamp((magnification - 1) / 0.35, 0, 1);

export function fullPitchHeight(w, h, l, b, distance, goalWidth, goalHeight = 1.6, goalDepth = .65) {
  // The near corners and the top of the goal project farther out than midfield.
  const near = 2 * FOV * (distance - b * C);
  const post = 2 * FOV * (distance - (goalWidth / 2 + .1) * C - (goalHeight + .1) * S);
  const halfSpan = Math.max((l + .5) / near, (l + goalDepth + .2) / post);
  const halfDepth = Math.max(b * S / near, (goalWidth / 2 * S + goalHeight * C) / post);
  return Math.min(.47 * w / halfSpan, .44 * h / halfDepth);
}

export function frameStudio(clip, vp, w, h, desired, distance, focus, weight = 1) {
  const [vx, vy, vw, vh] = vp.view;
  const sw = vp.cssWidth, sx = sw / vp.width, sy = vp.cssHeight / vp.height;
  const sh = vh * sy, zoom = desired / sh, f = desired / (2 * FOV);
  const cx = (vx + vw / 2) * sx * zoom, cy = (vp.height - vy - vh / 2) * sy * zoom;
  const { x, y, z = 0 } = focus || { x: 0, y: 0 };
  const scale = f * weight / (distance + y * C - z * S);
  const panX = cx + x * scale, panY = cy - (y * S + z * C) * scale;
  const left = sw * zoom >= w ? clamp(w / 2 - panX, w - sw * zoom, 0) : (w - sw * zoom) / 2;
  const top = desired >= h ? clamp(h / 2 - panY, h - desired, 0) : (h - desired) / 2;
  clip.style.width = `${sw}px`;
  clip.style.height = `${sh}px`;
  clip.style.transform = `translate(${left}px,${top}px) scale(${zoom})`;
  return { x0: left + cx, y0: top + cy, f, left, top, width: sw * zoom, height: desired, distance };
}

export function projectStudio({ x0, y0, f, distance }, { x, y, z = 0 }) {
  const scale = f / (distance + y * C - z * S);
  return { x: x0 + x * scale, y: y0 - (y * S + z * C) * scale };
}

export function drawNumbers(ctx, mapping, robots, seat) {
  const scale = mapping.f / mapping.distance;
  const small = scale < 32 || (scale < 60 && Object.keys(robots).length > 4);
  const radius = small ? 7 : 10;
  ctx.save();
  ctx.font = `bold ${small ? 10 : 12}px ui-monospace, monospace`;
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  const players = Object.values(robots).map(p => ({
    p, head: projectStudio(mapping, { x: p.x + .10 * Math.cos(p.yaw), y: p.y + .10 * Math.sin(p.yaw), z: p.z + .57 }),
    feet: projectStudio(mapping, { x: p.x, y: p.y }),
  }));
  const occupied = [];
  for (const { p, head, feet } of players) {
    const side = p.team_color === "blue" ? -1 : 1;
    const gap = radius + 4 + Math.min(18, scale * .09);
    let x = head.x, top = head.y - gap;
    // In a line-up, put the numbers beside the column instead of on the next player.
    if (players.some(q => q.p !== p && Math.abs(q.head.x - x) < gap &&
        q.head.y - radius < top && q.feet.y + radius > top)) {
      x += side * gap;
      top = (head.y + feet.y) / 2;
    }
    while (occupied.some(q => Math.hypot(q.x - x, q.top - top) < 2 * radius + 1)) {
      x += side * radius;
    }
    occupied.push({ x, top });
    if (Math.abs(x - head.x) > gap + 1) {
      ctx.beginPath();
      ctx.moveTo(head.x + side * gap * .55, top);
      ctx.lineTo(x, top);
      ctx.strokeStyle = "#ffffffb0";
      ctx.lineWidth = 1;
      ctx.stroke();
    }
    ctx.beginPath();
    ctx.arc(x, top, radius, 0, Math.PI * 2);
    ctx.fillStyle = p.name === seat ? "#d4fc73" : p.team_color === "blue" ? "#1665c6" : "#c82e41";
    ctx.fill();
    ctx.lineWidth = 1;
    ctx.strokeStyle = p.name === seat ? "#14272a" : "#ffffffb0";
    ctx.stroke();
    ctx.fillStyle = p.name === seat ? "#14272a" : "white";
    ctx.fillText(p.player_id, x, top + .5);
  }
  ctx.restore();
}

export function renderSize(baseHeight, aspect, zoom, quality, dpr) {
  const ratio = Math.min(1, quality / 1.2);
  // Cap both the longest side and total area of the SDL backing buffer.
  const ideal = baseHeight * zoom * quality + BAR;
  const height = Math.max(BAR + 1, Math.floor(Math.min(
    ideal, 4096 * ratio / dpr, 6144 * ratio / (dpr * aspect),
    Math.sqrt(16_000_000 / aspect) * ratio / dpr,
  )));
  return { width: Math.max(1, Math.floor((height - BAR) * aspect)), height };
}

export class PlayerScene {
  constructor(host, overlay, onChange) {
    Object.assign(this, { overlay, onChange, status: "idle", follow: true, renderZoom: 1 });
    this.clip = document.createElement("div");
    this.clip.className = "studio-clip";
    this.clip.hidden = true;
    host.append(this.clip);
    window.addEventListener("message", ({ source, origin, data }) => {
      if (!this.iframe || source !== this.iframe.contentWindow || origin !== location.origin) return;
      if (data?.type === "studio-viewport") {
        this.viewport = data;
      } else if (data?.type === "studio-frame") {
        this.frame = data.frame;
        this.frameAt = performance.now();
      } else if (data?.type === "studio-filament") {
        if (data.status === "error") {
          this.fail(data.error);
          return;
        }
        if (data.status === "reconnecting") {
          this.frame = null;
          this.detail = "3D 画面正在重连";
        }
      } else return;
      this.onChange();
    });
  }

  attach(url, seat, distance, field) {
    this.detach();
    Object.assign(this, { seat, distance, field, status: "loading", detail: "", loadingSince: performance.now() });
    if (!window.crossOriginIsolated || typeof SharedArrayBuffer === "undefined") {
      this.fail("请从本机工作台地址打开 3D 画面");
      return;
    }
    const iframe = this.iframe = document.createElement("iframe");
    iframe.title = "Filament 球员视野";
    iframe.tabIndex = -1;
    iframe.src = url;
    this.clip.append(iframe);
    this.onChange();
  }

  detach() {
    this.iframe?.remove();
    this.iframe = this.frame = this.viewport = this.mapping = null;
    this.resizing = false;
    this.frameAt = 0;
    this.status = "idle";
    this.clip.hidden = true;
  }

  fail(detail) {
    this.detach();
    Object.assign(this, { status: "error", detail });
    this.onChange();
  }

  layout(generation, magnification = 1, resolution = 1) {
    if (!this.iframe) return;
    const w = this.overlay.clientWidth, h = this.overlay.clientHeight;
    if (!w || !h) return;
    const { half_length: l, half_width: b } = this.field, d = this.distance;
    // Compact grounds fit in one view. Stadiums frame the player and leave
    // enough offscreen backing area for a pan without changing the WASM camera.
    const full = fullPitchHeight(w, h, l, b, d, this.field.goal_width, this.field.goal_height, this.field.goal_depth);
    const stadiumFollow = this.follow && l > 4;
    const baseHeight = stadiumFollow ? Math.max(full, h * 1.85) : full;
    const aspect = Math.max(1.65, w / baseHeight + (stadiumFollow ? .7 : .06));
    const size = renderSize(baseHeight, aspect, this.renderZoom, resolution, devicePixelRatio || 1);
    if (this.iframe.style.width !== `${size.width}px` || this.iframe.style.height !== `${size.height}px`) {
      this.resizing = true;
      Object.assign(this.iframe.style, { width: `${size.width}px`, height: `${size.height}px` });
    }
    // Keep the live canvas composited behind the loading cover, including
    // during resizes and reconnects. Hiding it can throttle its render loop.
    this.clip.hidden = false;
    const c = this.iframe.contentDocument?.querySelector("canvas"), vp = this.viewport;
    const self = this.frame?.robots?.[this.seat];
    const now = performance.now();
    const frameAge = now - this.frameAt;
    if (!self || this.frame.generation !== generation || frameAge > 1300 || !c || !vp) {
      this.mapping = null;
      if (this.status === "ready") this.loadingSince = now;
      this.status = "loading";
      if (now - this.loadingSince > (this.frameAt ? 4000 : 20000)) {
        this.detail = this.frameAt ? "3D 画面已中断" : "3D 球场加载较慢";
      }
      return;
    }
    // Keep the last projection during the resize; only switch it when Studio
    // draws at the new size, so scrolling does not clear the HUD or stop input.
    if (c.width !== vp.width || c.height !== vp.height ||
        vp.cssWidth !== size.width || vp.cssHeight !== size.height) return;
    this.resizing = false;
    const panWeight = stadiumFollow ? 1 : this.follow ? zoomFollowWeight(magnification) : 0;
    this.mapping = frameStudio(this.clip, vp, w, h, baseHeight * magnification, d,
      { x: self.x, y: self.y }, panWeight);
    this.status = "ready";
    this.detail = "";
  }

  project({ x, y, z = 0 }) {
    return this.mapping && projectStudio(this.mapping, { x, y, z });
  }

  unproject(x, y, z = 0) {
    if (!this.mapping) return null;
    const { x0, y0, f, left, top, width, height } = this.mapping;
    if (x < left || y < top || x >= left + width || y >= top + height) return null;
    const ry = (y0 - y) / f;
    const planeY = ((this.distance - z * S) * ry - z * C) / (S - C * ry);
    return { x: (x - x0) * (this.distance + planeY * C - z * S) / f, y: planeY };
  }
}
