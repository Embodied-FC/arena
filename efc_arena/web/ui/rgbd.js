// Loaded only by the host's private headless Chrome, never by the match console.
import * as T from "/vendor/three/three.module.js";
import { ArenaModels } from "./arena.js";
import { rigUrl } from "./robot-rig.js";
import { makeStadium } from "./stadium.js";

const NEAR = .05;
// Per page: at most 96 MiB for the half-float color and depth atlas, 64 MiB
// for the byte attachments, and 64 MiB for each of the two pixel pack buffers.
const MAX_ATLAS_PIXELS = 8 * 1024 * 1024;

function pinhole({ width, height, k }, far) {
  const [fx, , cx, , fy, cy] = k;
  // Raster pixel centers are at i+0.5. K uses pixel indices (0,0 is the
  // center of the top-left pixel). OpenGL looks down -Z with +Y up.
  const left = -(cx + .5) * NEAR / fx, top = (cy + .5) * NEAR / fy;
  const camera = new T.PerspectiveCamera(45, width / height, NEAR, far);
  camera.projectionMatrix.makePerspective(left, left + width * NEAR / fx,
    top, top - height * NEAR / fy, NEAR, far);
  camera.projectionMatrixInverse.copy(camera.projectionMatrix).invert();
  camera.layers.enableAll();
  return camera;
}

function readbackPass(sceneTarget, far) {
  const material = new T.ShaderMaterial({
    glslVersion: T.GLSL3, depthTest: false, depthWrite: false, toneMapped: false,
    uniforms: {
      colorImage: { value: sceneTarget.texture }, depthImage: { value: sceneTarget.depthTexture },
      logFar: { value: Math.log2(1 + far) },
      origin: { value: new T.Vector2() }, rows: { value: 0 },
    },
    vertexShader: "void main() { gl_Position = vec4(position.xy, 0, 1); }",
    fragmentShader: `
      uniform sampler2D colorImage, depthImage;
      uniform float logFar;
      uniform ivec2 origin;
      uniform int rows;
      layout(location = 0) out vec4 colorBytes;
      layout(location = 1) out vec4 depthBytes;
      #include <common>
      #include <tonemapping_pars_fragment>
      void main() {
        ivec2 tex = ivec2(gl_FragCoord.xy);
        tex = origin + ivec2(tex.x, rows - tex.y - 1);
        vec3 rgb = texelFetch(colorImage, tex, 0).rgb;
        colorBytes = sRGBTransferOETF(vec4(AgXToneMapping(rgb), 1.0));
        float d = texelFetch(depthImage, tex, 0).r;
        // Reverse Three.js's perspective log depth (interpolated view Z).
        // The clear depth denotes no surface, including the distant sky.
        float metres = d < 1.0 ? exp2(d * logFar) - 1.0 : 0.0;
        uint bits = floatBitsToUint(metres);
        depthBytes = vec4(uvec4(bits, bits >> 8, bits >> 16, bits >> 24) & 255u) / 255.0;
      }`,
  });
  material.uniforms.toneMappingExposure = { value: 1 };
  const mesh = new T.Mesh(new T.PlaneGeometry(2, 2), material);
  mesh.frustumCulled = false;
  const world = new T.Scene();
  world.add(mesh);
  return { world, camera: new T.Camera(), uniforms: material.uniforms };
}

// Fill the first shelf that has room. Tallest tiles go first, so a shelf's
// first tile fixes its height. Try several widths to minimize wasted pixels.
function pack(ordered, rowWidth) {
  const shelves = [], tiles = new Map();
  let width = 0, height = 0;
  for (const { id, width: w, height: h } of ordered) {
    let shelf = shelves.find(({ x }) => x + w <= rowWidth);
    if (!shelf) {
      shelf = { x: 0, y: height };
      shelves.push(shelf);
      height += h;
    }
    tiles.set(id, { x: shelf.x, y: shelf.y, width: w, height: h });
    shelf.x += w;
    width = Math.max(width, shelf.x);
  }
  return { tiles, width, height };
}

function plan(ordered, maxWidth, maxHeight) {
  if (!ordered.length) return;
  const widest = Math.max(...ordered.map(({ width }) => width));
  if (widest > maxWidth) return;
  const widths = new Set([widest, maxWidth]);
  let sum = 0;
  for (const { width } of ordered) {
    sum += width;
    if (sum >= widest && sum < maxWidth) widths.add(sum);
  }
  let best, pixels = MAX_ATLAS_PIXELS;
  for (const width of widths) {
    const candidate = pack(ordered, width);
    const area = candidate.width * candidate.height;
    if (candidate.height > maxHeight || area > pixels) continue;
    if (area === pixels && best && Math.max(candidate.width, candidate.height) >= Math.max(best.width, best.height)) {
      continue;
    }
    best = candidate;
    pixels = area;
  }
  return best;
}

function paginate(ordered, maxWidth, maxHeight) {
  const full = plan(ordered, maxWidth, maxHeight);
  if (full) return [full];
  const pages = [];
  for (let start = 0; start < ordered.length;) {
    let end = start + 1;
    let page = plan(ordered.slice(start, end), maxWidth, maxHeight);
    if (!page) throw Error(`RGB-D camera ${ordered[start].id} does not fit in a render target`);
    for (; end < ordered.length; end++) {
      const next = plan(ordered.slice(start, end + 1), maxWidth, maxHeight);
      if (!next) break;
      page = next;
    }
    pages.push(page);
    start = end;
  }
  return pages;
}

function assertGl(gl, operation) {
  if (gl.isContextLost()) throw Error("RGB-D WebGL context lost");
  const error = gl.getError();
  if (error !== gl.NO_ERROR) throw Error(`RGB-D ${operation}: WebGL error 0x${error.toString(16)}`);
}

async function waitForPixels(gl, sync) {
  const deadline = performance.now() + 10000;
  while (true) {
    const status = gl.clientWaitSync(sync, 0, 0);
    if (status === gl.ALREADY_SIGNALED || status === gl.CONDITION_SATISFIED) return;
    if (status !== gl.TIMEOUT_EXPIRED || gl.isContextLost()) {
      assertGl(gl, "pixel fence");
      throw Error("RGB-D GPU pixel fence failed");
    }
    if (performance.now() >= deadline) throw Error("RGB-D GPU pixel read timed out");
    await new Promise(resolve => setTimeout(resolve, 1));
  }
}

function copyViews(pixels, tiles, bounds, result) {
  const stride = bounds.width * 4, plane = stride * bounds.height;
  for (const { x, y, width, height, offset: start } of tiles) {
    let offset = start;
    const top = bounds.y + bounds.height - y - height;
    const first = top * stride + (x - bounds.x) * 4;
    const end = first + stride * height;
    const rowBytes = width * 4;
    for (let row = first; row < end; row += stride) {
      for (let p = row; p < row + rowBytes; p += 4) {
        result[offset++] = pixels[p];
        result[offset++] = pixels[p + 1];
        result[offset++] = pixels[p + 2];
      }
    }
    for (let row = plane + first; row < plane + end; row += stride) {
      result.set(pixels.subarray(row, row + rowBytes), offset);
      offset += rowBytes;
    }
  }
}

export async function createRgbd(config, prime, key) {
  const renderer = new T.WebGLRenderer({ antialias: false, alpha: false, logarithmicDepthBuffer: true });
  const world = new T.Scene();
  const manager = new T.LoadingManager();
  const textures = new Promise((resolve, reject) => {
    manager.onLoad = resolve;
    manager.onError = path => reject(Error(`RGB-D texture could not load: ${path}`));
    manager.itemStart("scene");
  });
  const ground = makeStadium(world, config.field, config.ball_radius, { sensor: true, manager });
  const models = new ArenaModels(world, ground, manager);
  const rosters = new Map();
  for (const [robotId, team] of Object.entries(config.teams)) {
    const id = config.rigs[robotId];
    if (!rosters.has(id)) rosters.set(id, []);
    rosters.get(id).push([robotId, team]);
  }
  // Use the same lighter mesh LOD as the observer's Lite view, but preserve
  // albedo and lighting. Finish and quality must not depend on spectator settings.
  await Promise.all([textures, (async () => {
    const loaded = await Promise.all(Array.from(rosters, async ([id, roster]) => {
      const response = await fetch(rigUrl(id, "lite"));
      if (!response.ok) throw Error(`RGB-D rig ${id}: HTTP ${response.status}`);
      return { id, roster, parts: await response.json() };
    }));
    models.configure(loaded, config, { lite: true });
    manager.itemEnd("scene");
  })()]);
  world.environment = ground.reflection;

  const far = Math.max(150, 7 * config.field.length, 3 * config.field.width);
  const gl = renderer.getContext();
  // The output attachments contain bytes, including the bit patterns of
  // floats. Never allow fixed function dithering to modify them.
  gl.disable(gl.DITHER);
  const [viewportWidth, viewportHeight] = gl.getParameter(gl.MAX_VIEWPORT_DIMS);
  const textureLimit = renderer.capabilities.maxTextureSize;
  const maxWidth = Math.min(viewportWidth, textureLimit);
  const maxHeight = Math.min(viewportHeight, textureLimit);
  const cameras = new Map(Object.entries(config.cameras).map(([id, calibration]) => {
    const { width, height } = calibration;
    if (!Number.isSafeInteger(width) || !Number.isSafeInteger(height) || width < 1 || height < 1 ||
        width > maxWidth || height > maxHeight || width * height > MAX_ATLAS_PIXELS) {
      throw Error(`RGB-D camera ${id}: invalid image size ${width}x${height}`);
    }
    return [id, { id, width, height, camera: pinhole(calibration, far) }];
  }));
  const ordered = [...cameras.values()].sort((a, b) => b.height - a.height || b.width - a.width);
  if (!ordered.length) throw Error("RGB-D requires at least one camera");
  const rosterPages = paginate(ordered, maxWidth, maxHeight);
  const widest = Math.max(...rosterPages.map(page => page.width));
  const tallest = Math.max(...rosterPages.map(page => page.height));
  const shared = widest * tallest <= MAX_ATLAS_PIXELS ? { width: widest, height: tallest } : null;
  const initial = shared ?? rosterPages[0];
  const scene = new T.WebGLRenderTarget(initial.width, initial.height, {
    type: T.HalfFloatType,
    minFilter: T.NearestFilter, magFilter: T.NearestFilter,
    depthTexture: new T.DepthTexture(initial.width, initial.height, T.UnsignedIntType),
  });
  const output = new T.WebGLRenderTarget(initial.width, initial.height, {
    count: 2, depthBuffer: false, minFilter: T.NearestFilter, magFilter: T.NearestFilter,
  });
  scene.scissorTest = output.scissorTest = true;
  const readback = readbackPass(scene, far);
  const rotation = new T.Matrix4();
  const slots = Array.from({ length: 2 }, () => {
    const buffer = gl.createBuffer();
    if (!buffer) throw Error("RGB-D pixel buffer allocation failed");
    return { buffer, pixels: new Uint8Array(), busy: false };
  });
  let sceneTurn = Promise.resolve();
  let lastReadback;
  let gpuFailure;

  // Pose changes are shared by a whole exposure; only visibility and the
  // camera transform vary between views. ArenaModels handles per-view culling.
  world.matrixWorldAutoUpdate = false;
  function pose(poses, ball) {
    for (const [name, unit] of models.units) models.poseRobot(unit, poses[name]);
    models.poseBall(ball);
    world.updateMatrixWorld();
  }

  function draw(tiles, bounds) {
    for (const { x, y, width, height, view, camera } of tiles) {
      const { position, rotation: m } = view;
      camera.position.fromArray(position);
      camera.quaternion.setFromRotationMatrix(rotation.set(
        m[0], m[1], m[2], 0, m[3], m[4], m[5], 0, m[6], m[7], m[8], 0, 0, 0, 0, 1));
      ground.updateStands(camera.position);
      models.drawRobots(camera);
      scene.viewport.set(x, y, width, height);
      scene.scissor.copy(scene.viewport);
      renderer.setRenderTarget(scene);
      renderer.render(world, camera);
    }
    readback.uniforms.origin.value.set(bounds.x, bounds.y);
    readback.uniforms.rows.value = bounds.height;
    output.viewport.set(0, 0, bounds.width, bounds.height);
    output.scissor.copy(output.viewport);
    renderer.setRenderTarget(output);
    renderer.render(readback.world, readback.camera);
  }

  async function readPage(slot, tiles, result) {
    const x = Math.min(...tiles.map(tile => tile.x)), y = Math.min(...tiles.map(tile => tile.y));
    const width = Math.max(...tiles.map(tile => tile.x + tile.width)) - x;
    const height = Math.max(...tiles.map(tile => tile.y + tile.height)) - y;
    const bounds = { x, y, width, height };
    const planeBytes = width * height * 4;
    let sync;
    try {
      if (gpuFailure) throw gpuFailure;
      if (gl.isContextLost()) throw Error("RGB-D WebGL context lost");
      try {
        draw(tiles, bounds);
        gl.bindBuffer(gl.PIXEL_PACK_BUFFER, slot.buffer);
        if (slot.pixels.byteLength < 2 * planeBytes) {
          gl.bufferData(gl.PIXEL_PACK_BUFFER, 2 * planeBytes, gl.STREAM_READ);
          slot.pixels = new Uint8Array(2 * planeBytes);
        }
        // Three still has output bound. The next page may use the same
        // framebuffer after these copies are queued.
        for (let i = 0; i < 2; i++) {
          gl.readBuffer(gl.COLOR_ATTACHMENT0 + i);
          gl.readPixels(0, 0, width, height, gl.RGBA, gl.UNSIGNED_BYTE, i * planeBytes);
        }
        sync = gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE, 0);
        if (!sync) throw Error("RGB-D GPU pixel fence allocation failed");
        gl.flush();
      } finally {
        gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);
        renderer.setRenderTarget(null);
      }
      await waitForPixels(gl, sync);
      if (gpuFailure) throw gpuFailure;
      gl.bindBuffer(gl.PIXEL_PACK_BUFFER, slot.buffer);
      try {
        gl.getBufferSubData(gl.PIXEL_PACK_BUFFER, 0, slot.pixels, 0, 2 * planeBytes);
        assertGl(gl, "framebuffer readback");
      } finally {
        gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);
      }
      if (result) copyViews(slot.pixels, tiles, bounds, result);
    } catch (error) {
      // GL errors belong to the context. With overlapping batches the first
      // readback to check can observe an error caused by either batch.
      gpuFailure ??= error;
      throw gpuFailure;
    } finally {
      if (sync) gl.deleteSync(sync);
    }
  }

  async function render({ poses, ball, views }, warmup = false) {
    if (!views.length) return new Uint8Array();
    if (gpuFailure) throw gpuFailure;
    const requested = new Map();
    let size = 0;
    for (const view of views) {
      const id = String(view.id), calibration = cameras.get(id);
      if (!calibration || requested.has(id)) throw Error("RGB-D batch contains unknown or duplicate cameras");
      const { camera, width, height } = calibration;
      requested.set(id, { view, camera, offset: size });
      size += 7 * width * height;
    }
    const result = warmup ? undefined : new Uint8Array(size);
    let pages = rosterPages;
    if (requested.size !== cameras.size) {
      const active = ordered.filter(({ id }) => requested.has(id));
      const compact = plan(active, shared?.width ?? maxWidth, shared?.height ?? maxHeight);
      if (compact) pages = [compact];
    }
    const selected = pages.map(page => ({
      extent: shared ?? page,
      tiles: [...page.tiles].flatMap(([id, tile]) =>
        requested.has(id) ? [{ ...tile, ...requested.get(id) }] : []),
    })).filter(({ tiles }) => tiles.length);
    const slot = slots.find(candidate => !candidate.busy);
    if (!slot) throw Error("RGB-D batches exceed the two GPU readback slots");
    slot.busy = true;
    const before = sceneTurn;
    let release;
    sceneTurn = new Promise(resolve => { release = resolve; });
    try {
      await before;
      if (gpuFailure) throw gpuFailure;
      pose(poses, ball);
      for (let i = 0; i < selected.length; i++) {
        const { extent, tiles } = selected[i];
        const { width, height } = extent;
        if (width !== scene.width || height !== scene.height) {
          // Extreme aspect combinations may need different target sizes.
          // Finish the previous GPU copy before replacing the textures.
          await lastReadback;
          scene.setSize(width, height);
          output.setSize(width, height);
        }
        lastReadback = readPage(slot, tiles, result);
        // readPage submits the copies before waiting. The next exposure may
        // pose the scene as soon as this batch has submitted its final page.
        if (i === selected.length - 1) release();
        await lastReadback;
      }
      return result;
    } finally {
      release();
      slot.busy = false;
    }
  }

  // The initial exposure compiles the scene and exercises the same GPU
  // readback path before any sensor timestamps are accepted.
  await render(prime, true);
  return async (path, frame) => {
    // The DevTools promise is only an acknowledgement. Its value never
    // contains the atlas or any seat's pixels.
    const response = await fetch(path, {
      method: "POST", body: await render(frame), redirect: "error",
      headers: { "X-Arena-Camera": key },
    });
    if (response.status !== 204) throw Error(`RGB-D upload: HTTP ${response.status}`);
  };
}
