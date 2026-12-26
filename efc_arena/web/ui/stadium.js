import * as T from "/vendor/three/three.module.js";
import { cornerFlagPositions, paintFieldMarkings } from "../field-markings.js";
import { rigTexture } from "./robot-rig.js";

const paint = color => new T.MeshBasicMaterial({ color });
function surface(color, roughness, metalness = 0) {
  const mat = new T.MeshStandardMaterial({ color, roughness, metalness });
  // Medium-high contrast after AgX, before converting linear output to sRGB.
  mat.onBeforeCompile = shader => {
    shader.fragmentShader = shader.fragmentShader.replace("#include <tonemapping_fragment>", `
      #include <tonemapping_fragment>
      vec3 rgb = pow(max(gl_FragColor.rgb, vec3(0.0)), vec3(1.19)) * 1.12;
      gl_FragColor.rgb = max(mix(vec3(dot(rgb, vec3(.2126,.7152,.0722))), rgb, 1.14), vec3(0.));
    `);
  };
  return mat;
}
function texture(path, color = true, manager) {
  const map = new T.TextureLoader(manager).load(path);
  if (color) map.colorSpace = T.SRGBColorSpace;
  map.wrapS = map.wrapT = T.RepeatWrapping;
  map.anisotropy = 4;
  return map;
}

function canvasMap(width, height, draw) {
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  draw(canvas.getContext("2d"));
  const map = new T.CanvasTexture(canvas);
  map.colorSpace = T.SRGBColorSpace;
  map.wrapS = map.wrapT = T.RepeatWrapping;
  map.anisotropy = 4;
  return map;
}

function arenaReflection(manager) {
  const cube = new T.CubeTexture();
  cube.type = T.HalfFloatType;
  cube.colorSpace = T.LinearSRGBColorSpace;
  new T.ImageLoader(manager).load("/arena.png", strip => {
    const side = strip.height;
    const face = document.createElement("canvas");
    face.width = face.height = side;
    const c = face.getContext("2d", { willReadFrequently: true });
    const linear = Array.from({ length: 256 }, (_, n) =>
      new T.Color().setRGB(n / 255, 0, 0, T.SRGBColorSpace).r);
    // Keep the arena below the horizon and add broad HDR panels above it.
    // Three prefilters these once; their reflections follow the moving shell.
    cube.images = Array.from({ length: 6 }, (_, i) => {
      c.drawImage(strip, -i * side, 0);
      const src = c.getImageData(0, 0, side, side).data;
      const hdr = new Uint16Array(src.length);
      for (let y = 0; y < side; y++) for (let x = 0; x < side; x++) {
        const u = (x + .5) / side, v = (y + .5) / side, j = 4 * (y * side + x);
        let light = 0;
        if (i === 2) {
          if (Math.hypot(u - .29, v - .33) < .235) light = 10;
          if (Math.abs(u - .75) < .14 && Math.abs(v - .64) < .23) light = 5;
        } else if (i !== 3 && v < .24 && v > .095 && u > .14 && u < .86) {
          light = i === 1 || i === 4 ? 4.8 : 2.2;
        }
        for (let k = 0; k < 3; k++) {
          hdr[j+k] = T.DataUtils.toHalfFloat(linear[src[j+k]] * 1.5 + light * (1 + k * .05));
        }
        hdr[j+3] = T.DataUtils.toHalfFloat(1);
      }
      return new T.DataTexture(hdr, side, side, T.RGBAFormat, T.HalfFloatType);
    });
    cube.needsUpdate = true;
  });
  return cube;
}

// A low-resolution irradiance grid gives the two touchlines different exposure.
// The paint and grass sample the same world-space falloff, independent of the camera.
function fieldPlane(w, h, L, W) {
  const geo = new T.PlaneGeometry(w, h, 72, 44);
  const pos = geo.attributes.position;
  const colors = [];
  for (let i = 0; i < pos.count; i++) {
    const x = pos.getX(i) / L, y = pos.getY(i) / W;
    const pool = (u, v) => Math.exp(-3.2 * (u * u + v * v));
    const lux = .68 + .48 * pool(x + .5, y + .21) + .65 * pool(x - .48, y - .03)
      + .23 * pool(x + .09, y - .42) - .29 * T.MathUtils.smoothstep(y + .21 * x, .38, .99)
      - .24 * T.MathUtils.smoothstep(Math.max(Math.abs(x), Math.abs(y)), .84, 1.13);
    colors.push(lux * .94, lux, lux * 1.03);
  }
  geo.setAttribute("color", new T.Float32BufferAttribute(colors, 3));
  return geo;
}

function mesh(parent, geometry, material, x = 0, y = 0, z = 0) {
  const m = new T.Mesh(geometry, material);
  m.position.set(x, y, z);
  parent.add(m);
  return m;
}

// Match the five rows and seat pattern in tools/generate_pitch_art.py.
// The long sides fill the corners; the short sides stop at the adjoining step.
function terrace(edge, length, geometry, material, overlap) {
  const deep = 0x104456, teal = 0x237787, lime = 0xbdda62, white = 0xd5e2de;
  const seats = [deep, deep, teal, teal, white, teal, deep, deep, lime, teal, teal];
  const group = new T.Group(), pieces = [];
  const box = (color, x, y, z, w, d, h, tilt = 0) => {
    const transform = new T.Matrix4().makeRotationX(tilt).scale(new T.Vector3(w, d, h));
    pieces.push([transform.setPosition(x, edge + y, z), new T.Color(color)]);
  };
  const strip = (color, y, z, d, h) => box(color, 0, y, z, length + 2 * y + overlap * d, d, h);
  function batch(layer) {
    const bank = new T.InstancedMesh(geometry, material, pieces.length);
    pieces.forEach(([matrix, color], i) => {
      bank.setMatrixAt(i, matrix);
      bank.setColorAt(i, color);
    });
    bank.layers.set(layer);
    group.add(bank);
    pieces.length = 0;
  }
  strip(0x43535f, -.30, -.042, .64, .07);
  strip(0x092638, .05, .17, .1, .42);
  strip(lime, .05, .39, .11, .02);
  const panels = Math.round(length), w = length / panels;
  for (let i = 0; i < panels; i++) {
    box(i % 2 ? deep : teal, (i + .5) * w - length / 2, -.01, .19, w - .08, .03, .28);
  }
  batch(0); // Keep pitch-side boards in the sharp foreground.

  strip(0x082c38, 3.22, 1.38, .14, 2.76);
  strip(teal, 3.14, 2.32, .04, .09);
  strip(white, 3.2, 2.78, .31, .06);
  for (let row = 0; row < 5; row++) {
    const y = .41 + row * .61, z = .19 + row * .30;
    strip(0x66747e, y, z - .16, .61, .32);
    strip(0x17252f, y - .31, z - .05, .02, .044);
    const columns = Math.floor((length + 2 * y - .61) / (2 * .51));
    for (let column = -columns; column < columns; column++) {
      const i = (column % 16 + 16) % 16;
      if (i === 7 || i === 8) continue;
      const x = (column + .5) * .51;
      const color = seats[(i + row) % seats.length];
      box(color, x, y, z + .054, .425, .37, .092);
      box(color, x, y + .165, z + .207, .425, .058, .24, -.15);
    }
  }
  batch(STANDS);
  return group;
}

const STANDS = 1;

// Keep the playable scene out of the blur kernel, even through the goal net.
function standFocus(world) {
  const sky = world.background;
  const target = new T.WebGLRenderTarget(1, 1, {
    depthTexture: new T.DepthTexture(1, 1), colorSpace: T.SRGBColorSpace,
  });
  const backdrop = mesh(world, new T.PlaneGeometry(2, 2), new T.ShaderMaterial({
    depthWrite: false,
    uniforms: { stands: { value: target.texture }, depthMap: { value: target.depthTexture }, sky: { value: sky } },
    vertexShader: `
      varying vec2 coords, clip;
      varying vec3 viewRay;
      void main() {
        coords = uv;
        clip = vec2(projectionMatrix[2][2], projectionMatrix[3][2]);
        viewRay = vec3(position.xy / vec2(projectionMatrix[0][0], projectionMatrix[1][1]), -1.);
        gl_Position = vec4(position.xy, 1., 1.);
      }`,
    fragmentShader: `
      uniform sampler2D stands, depthMap;
      uniform vec3 sky;
      varying vec2 coords, clip;
      varying vec3 viewRay;
      void main() {
        // Radial distance, not just view Z: the eye lens covers a very wide arc.
        float depth = texture2D(depthMap, coords).r;
        float range = length(viewRay) * clip.y / (2. * depth - 1. + clip.x);
        vec2 size = vec2(textureSize(stands, 0));
        // Pair adjacent Gaussian weights with bilinear filtering: 5x5 at native
        // resolution in nine reads, without stretching coarse mip levels.
        float sigma = clamp(size.y * mix(.0006, .00115, smoothstep(6., 25., range)), .5, 1.25);
        vec2 weights = exp(-vec2(1., 4.) / (2. * sigma * sigma));
        float pair = weights.x + weights.y;
        vec2 stepUV = (1. + weights.y / pair) / size;
        float center = 1. / (1. + 2. * pair);
        float side = pair * center;
        vec4 color = vec4(0.);
        for (int i = -1; i <= 1; i++) for (int j = -1; j <= 1; j++) {
          float weight = (i == 0 ? center : side) * (j == 0 ? center : side);
          color += weight * texture2D(stands, coords + vec2(i, j) * stepUV);
        }
        gl_FragColor = vec4(color.rgb / max(color.a, .0001), 1.);
        #include <tonemapping_fragment>
        // The main scene clears to sky without tone mapping.
        gl_FragColor.rgb = mix(sky, gl_FragColor.rgb, color.a);
        #include <colorspace_fragment>
      }`,
  }));
  backdrop.frustumCulled = false;
  backdrop.renderOrder = 100; // Only shade pixels left uncovered by opaque field geometry.
  backdrop.visible = false;
  return {
    prepare(renderer, camera, enabled) {
      if (!enabled) {
        if (backdrop.visible) target.dispose();
        backdrop.visible = false;
        camera.layers.enable(STANDS);
        return;
      }
      const { width, height } = renderer.domElement;
      target.setSize(width, height);
      const shadows = renderer.shadowMap.enabled;
      const alpha = renderer.getClearAlpha();
      camera.layers.set(STANDS);
      renderer.shadowMap.enabled = false;
      world.background = null;
      renderer.setClearAlpha(0);
      try {
        renderer.setRenderTarget(target);
        renderer.render(world, camera);
      } finally {
        renderer.setRenderTarget(null);
        renderer.setClearAlpha(alpha);
        world.background = sky;
        renderer.shadowMap.enabled = shadows;
        camera.layers.set(0);
      }
      backdrop.visible = true;
    },
    dispose: () => target.dispose(),
  };
}

function stands(world, L, W, gap, full) {
  const sides = [], geometry = new T.BoxGeometry();
  // Shade the bottom of each riser and the inside corner of the seat, even
  // without shadow maps. All four banks share this geometry.
  const pos = geometry.attributes.position, colors = [];
  for (let i = 0; i < pos.count; i++) {
    const light = pos.getZ(i) < 0 ? .32 : pos.getY(i) > 0 ? .58 : 1;
    colors.push(light, light, light);
  }
  geometry.setAttribute("color", new T.Float32BufferAttribute(colors, 3));
  const material = new T.MeshLambertMaterial({ vertexColors: true });
  for (let i = 0; i < (full ? 4 : 1); i++) {
    const edge = (i % 2 ? L : W) + gap, length = ((i % 2 ? W : L) + gap) * 2;
    const block = terrace(edge, length, geometry, material, i % 2 ? -1 : 1);
    world.add(block);
    block.rotation.z = i * Math.PI / 2;
    sides.push({ block, edge, normal: new T.Vector3(0, 1, 0).applyQuaternion(block.quaternion) });
  }
  return position => {
    for (const { block, edge, normal } of sides) block.visible = position.dot(normal) < edge;
  };
}

function daylight(world, scale, sensor) {
  const dome = new T.SphereGeometry(120*scale, 32, 18, 0, 2 * Math.PI, 0, Math.PI / 2);
  dome.rotateX(Math.PI / 2);
  const pos = dome.attributes.position, colors = [];
  const horizon = new T.Color(0xd9f3ff), zenith = new T.Color(0x347fc1);
  for (let i = 0; i < pos.count; i++) {
    const elevation = Math.max(0, pos.getZ(i) / dome.parameters.radius);
    const light = horizon.clone().lerp(zenith, 1 - Math.exp(-3.6 * elevation));
    colors.push(light.r, light.g, light.b);
  }
  dome.setAttribute("color", new T.Float32BufferAttribute(colors, 3));
  mesh(world, dome, new T.MeshBasicMaterial({
    vertexColors: true, side: T.BackSide, fog: false, depthWrite: !sensor,
  }))
    .layers.set(STANDS);
}

export function makeStadium(world, field, radius, { sensor = false, manager } = {}) {
  const L = field.length / 2, W = field.width / 2;
  const scale = Math.max(1, L / 11), border = Math.max(1.5, field.border_strip_width ?? 0);
  world.background = new T.Color(0xaccfdf);
  daylight(world, scale, sensor);
  world.fog = new T.FogExp2(0x90afbc, .008 / scale);
  world.environmentRotation.x = Math.PI / 2;
  world.environmentIntensity = .42;
  const sky = new T.HemisphereLight(0xc9deff, 0x69797a, .65);
  sky.position.set(0, 0, 1);
  world.add(sky);
  const sun = new T.DirectionalLight(0xfff4e7, 3.8);
  sun.position.set(6, -7, 14).multiplyScalar(scale);
  sun.castShadow = true;
  const span = Math.hypot(L, W) + 2;
  Object.assign(sun.shadow.camera, { left: -span, right: span, top: span, bottom: -span, near: .1, far: 45*scale });
  sun.shadow.mapSize.set(2048, 2048);
  sun.shadow.bias = -.00024;
  sun.shadow.normalBias = .006;
  sun.shadow.radius = 1;
  world.add(sun);
  const rim = new T.DirectionalLight(0xd7eaff, .72);
  rim.position.set(-2, 3, 3.6);
  world.add(rim);
  for (const light of [sky, sun, rim]) light.layers.enable(STANDS);
  mesh(world, new T.PlaneGeometry(250*scale, 250*scale), paint(scale > 1 ? 0x273c40 : 0x485860), 0, 0, -.04).layers.set(STANDS);
  const grass = texture("/turf.png", true, manager);
  grass.repeat.set((L + border) * .875, (W + border) * .875);
  const turf = surface(0xd1f2e8, 1);
  turf.map = grass;
  turf.vertexColors = true;
  mesh(world, fieldPlane(2 * (L + border), 2 * (W + border), L, W), turf).receiveShadow = true;
  const margin = Math.max(.2, (field.line_width ?? .05) / 2 + .02);
  const marks = canvasMap(2048, 1280, c => {
    const a = L + margin, b = W + margin;
    c.translate(1024, 640); c.scale(1024 / a, 640 / b);
    paintFieldMarkings(c, field, { color: "#fafbea" });
  });
  const lines = surface(0xeaf5ec, .94);
  Object.assign(lines, { map: marks, transparent: true, depthWrite: false, vertexColors: true });
  mesh(world, fieldPlane(2 * (L + margin), 2 * (W + margin), L, W), lines, 0, 0, .003).receiveShadow = true;
  const white = surface(0xf9faff, .4, .12);
  const corners = cornerFlagPositions(field);
  if (corners.length) {
    const flag = paint(0xffa916);
    for (const [x, y] of corners) {
      mesh(world, new T.CylinderGeometry(.018, .018, 1.55, 8), white, x, y, .775).rotation.x = Math.PI/2;
      mesh(world, new T.BoxGeometry(.4, .016, .26), flag, x+Math.sign(x)*.2, y, 1.42);
    }
  }
  const r = field.goal_post_radius, H = field.goal_height + r, G = field.goal_width / 2 + r;
  const net = canvasMap(64, 64, c => {
    c.fillStyle = "#ffffff"; c.fillRect(0, 0, 3, 64); c.fillRect(0, 0, 64, 3);
  });
  for (const s of [-1, 1]) {
    const x = L * s, d = field.goal_depth * s;
    for (const t of [-1, 1]) {
      const post = mesh(world, new T.CylinderGeometry(r, r, H, 12), white, x, t * G, H / 2);
      post.rotation.x = Math.PI / 2; post.castShadow = true;
      mesh(world, new T.BoxGeometry(Math.abs(d), r, r), white, x + d / 2, t * G, H);
    }
    mesh(world, new T.CylinderGeometry(r, r, 2 * G + r * 2, 12), white, x, 0, H).castShadow = true;
    function grid(w, h, X, Y, Z, rx, ry) {
      const map = net.clone();
      map.repeat.set(w / .09, h / .09);
      // Goal net threads write depth in the camera while the open holes
      // still report the surface behind them.
      const mat = new T.MeshBasicMaterial({
        map, side: T.DoubleSide, transparent: !sensor, opacity: sensor ? 1 : .8,
        depthWrite: sensor, alphaTest: sensor ? .3 : 0,
      });
      mesh(world, new T.PlaneGeometry(w, h), mat, X, Y, Z).rotation.set(rx, ry, 0);
    }
    grid(H, 2 * G, x + d, 0, H / 2, 0, Math.PI / 2);
    grid(Math.abs(d), 2 * G, x + d / 2, 0, H, 0, 0);
    for (const t of [-1, 1]) grid(Math.abs(d), H, x + d / 2, t * G, H / 2, Math.PI / 2, 0);
  }
  const updateStands = stands(world, L, W, border + .6, field.full_stands ?? true);
  const ballMaterial = surface(0xffffff, .58);
  ballMaterial.map = texture("/football.png", true, manager);
  const ball = mesh(world, new T.SphereGeometry(radius, 48, 32), ballMaterial);
  ball.castShadow = ball.receiveShadow = true;
  const reflection = arenaReflection(manager);
  if (sensor) return { ball, updateStands, reflection };
  const shadow = canvasMap(64, 64, c => {
    const g = c.createRadialGradient(32, 32, 1, 32, 32, 32);
    g.addColorStop(0, "#021211b5"); g.addColorStop(1, "#02121100");
    c.fillStyle = g; c.fillRect(0, 0, 64, 64);
  });
  const contact = size => mesh(world, new T.PlaneGeometry(size, size * .78),
    new T.MeshBasicMaterial({ map: shadow, transparent: true, depthWrite: false }));
  return { ball, contact, updateStands, reflection, focus: standFocus(world),
    ballShadow: contact(radius * 3.4) };
}

export function robotPartMaterial(part, lite, rigId, manager) {
  const { rgba } = part;
  const map = rigTexture(part.texture, rigId);
  const orm = rigTexture(part.orm, rigId);
  const color = rgba ? new T.Color(rgba[0], rgba[1], rgba[2]) : new T.Color(map ? 0xffffff : 0x7a8692);
  const roughness = part.roughness ?? (map ? .73 : .48);
  const metalness = part.metalness ?? (map ? 1 : .16);
  const material = surface(color, roughness, lite ? part.lite_metalness ?? Math.min(metalness, .55) : metalness);
  if (rgba?.[3] < 1) {
    material.opacity = rgba[3];
    material.transparent = true;
    material.depthWrite = false;
  }
  if (map) material.map = texture(map, true, manager);
  if (orm) material.metalnessMap = material.roughnessMap = texture(orm, false, manager);
  return material;
}
