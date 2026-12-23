import * as T from "/vendor/three/three.module.js";

const fadeMs = 180, blendMs = 130;
const groundUp = new T.Vector3(0, 0, 1);

// Convert a pointer on the rendered canvas to the same metre coordinates
// used by the heat sampler. Reject the sky, grandstand and grass run-off.
export function tacticalGroundPoint(canvas, camera, field, clientX, clientY, yUp = false) {
  if (!Number.isFinite(clientX) || !Number.isFinite(clientY)) return null;
  const box = canvas.getBoundingClientRect();
  if (!(box.width && box.height)) return null;
  const u = (clientX - box.left) / box.width, v = (clientY - box.top) / box.height;
  if (u < 0 || u > 1 || v < 0 || v > 1) return null;
  const ray = new T.Raycaster();
  ray.setFromCamera(new T.Vector2(2 * u - 1, 1 - 2 * v), camera);
  const normal = yUp ? T.Object3D.DEFAULT_UP : groundUp;
  if (ray.ray.direction.dot(normal) >= 0) return null;
  const point = ray.ray.intersectPlane(new T.Plane(normal, 0), new T.Vector3());
  if (!point) return null;
  const L = field.length / 2, W = field.width / 2, y = yUp ? -point.z : point.y;
  if (Math.abs(point.x) > L + 1e-6 || Math.abs(y) > W + 1e-6) return null;
  return { x: T.MathUtils.clamp(point.x, -L, L), y: T.MathUtils.clamp(y, -W, W) };
}

const vertexShader = `
  varying vec2 fieldUV;
  #include <fog_pars_vertex>
  void main() {
    fieldUV = uv;
    vec4 mvPosition = modelViewMatrix * vec4(position, 1.0);
    gl_Position = projectionMatrix * mvPosition;
    #include <fog_vertex>
  }
`;

const fragmentShader = `
  varying vec2 fieldUV;
  uniform sampler2D previousMap, nextMap;
  uniform float progress, visibility;
  #include <fog_pars_fragment>
  void main() {
    vec4 first = texture2D(previousMap, fieldUV);
    vec4 next = texture2D(nextMap, fieldUV);
    float alpha = mix(first.a, next.a, progress);
    vec3 color = mix(first.rgb * first.a, next.rgb * next.a, progress) / max(alpha, 0.00001);
    gl_FragColor = vec4(color, alpha * visibility);
    #include <colorspace_fragment>
    #include <fog_fragment>
  }
`;

function snapshot(source, texture) {
  // The sampler reuses and may resize its canvas. Keep the two displayed
  // samples independent of it, and update a texture only for a new sample.
  if (!texture || texture.image.width !== source.width || texture.image.height !== source.height) {
    texture?.dispose();
    const canvas = document.createElement("canvas");
    canvas.width = source.width;
    canvas.height = source.height;
    texture = new T.CanvasTexture(canvas);
    texture.colorSpace = T.SRGBColorSpace;
    texture.anisotropy = 4;
  }
  const ctx = texture.image.getContext("2d");
  ctx.clearRect(0, 0, source.width, source.height);
  ctx.drawImage(source, 0, 0);
  texture.needsUpdate = true;
  return texture;
}

function pinRing(radius) {
  const group = new T.Group();
  const add = (geometry, color, order) => {
    const item = new T.Mesh(geometry, new T.MeshBasicMaterial({
      color, transparent: true, toneMapped: false, depthWrite: false,
    }));
    item.renderOrder = order;
    group.add(item);
  };
  add(new T.RingGeometry(.77 * radius, 1.23 * radius, 32), "#061a23", 1);
  add(new T.RingGeometry(.89 * radius, 1.11 * radius, 32), "#fff8b0", 2);
  add(new T.CircleGeometry(.16 * radius, 16), "#ffffff", 2);
  return group;
}

export function tacticalTurf(world, { length, width }, yUp = false) {
  let plane, pin, from, to, pending, source, revision, point;
  let started, last, opacity = 0, target = 0;

  function mount() {
    const uniforms = T.UniformsUtils.merge([T.UniformsLib.fog, {
      previousMap: { value: null }, nextMap: { value: null },
      progress: { value: 1 }, visibility: { value: 0 },
    }]);
    const material = new T.ShaderMaterial({
      uniforms, vertexShader, fragmentShader, transparent: true,
      depthWrite: false, fog: true, toneMapped: false,
    });
    plane = new T.Mesh(new T.PlaneGeometry(length, width), material);
    // The plane's upper UV edge is +Y in field coordinates, matching the raster.
    if (yUp) {
      plane.rotation.x = -Math.PI / 2;
      plane.position.y = .005;
    } else {
      plane.position.z = .0015;
    }
    plane.renderOrder = -1; // Paint the heat beneath markings and shadows.
    world.add(plane);
  }

  function dispose() {
    plane?.removeFromParent();
    plane?.geometry.dispose();
    plane?.material.dispose();
    pin?.removeFromParent();
    pin?.traverse(item => {
      item.geometry?.dispose();
      item.material?.dispose();
    });
    from?.dispose();
    to?.dispose();
    plane = pin = from = to = pending = source = revision = point = started = last = undefined;
    opacity = target = 0;
  }

  function setSurface(surface, options = {}) {
    const canvas = surface?.canvas;
    const alpha = options.opacity ?? 1;
    target = canvas?.width > 0 && canvas.height > 0 && Number.isFinite(alpha)
      ? T.MathUtils.clamp(alpha, 0, 1) : 0;
    point = target && options.point;
    if (!target) {
      pending = source = revision = undefined;
      return;
    }
    const stamp = surface.revision ?? surface;
    if (canvas !== source || stamp !== revision) pending = canvas;
    source = canvas;
    revision = stamp;
  }

  function advance(now, reduced = false) {
    if (!target && !plane) return;
    const delta = now - (last ?? now);
    last = now;
    opacity = reduced ? target : opacity + Math.sign(target - opacity) *
      Math.min(Math.abs(target - opacity), Math.max(0, delta) / fadeMs);
    if (!target && opacity === 0) {
      dispose();
      return;
    }
    if (!plane) mount();
    const uniforms = plane.material.uniforms;
    const completed = reduced || started === undefined || now - started >= blendMs;
    // Coalesce faster updates until the current blend ends; the next blend
    // starts with exactly the pixels that were just on screen.
    if (pending && completed) {
      [from, to] = [to, snapshot(pending, from)];
      pending = undefined;
      started = from ? now : undefined;
    }
    uniforms.previousMap.value = from || to;
    uniforms.nextMap.value = to;
    uniforms.progress.value = reduced || started === undefined ? 1 :
      T.MathUtils.smoothstep(now - started, 0, blendMs);
    uniforms.visibility.value = opacity;
    plane.visible = opacity > 0;

    const x = point?.x ?? point?.[0], y = point?.y ?? point?.[1];
    const marked = Number.isFinite(x) && Number.isFinite(y) &&
      Math.abs(x) <= length / 2 && Math.abs(y) <= width / 2;
    if (marked && !pin) {
      pin = pinRing(T.MathUtils.clamp(length / 73, .12, .74));
      if (yUp) pin.rotation.x = -Math.PI / 2;
      world.add(pin);
    }
    if (pin) {
      pin.visible = marked && opacity > 0;
      if (pin.visible) {
        if (yUp) pin.position.set(x, .024, -y);
        else pin.position.set(x, y, .014);
        for (const ring of pin.children) ring.material.opacity = opacity;
      }
    }
  }

  return { setSurface, advance, dispose };
}
