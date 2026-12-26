// Shared shape contract for program telemetry and analysis draw output.
const keyPattern = /^[a-z][a-z0-9_.-]*(?:\/[a-z0-9][a-z0-9_.-]*)+(?![\s\S])/;
const isRecord = value => value !== null && typeof value === "object" && !Array.isArray(value);
const coordinate = value => Number.isFinite(value) && Math.abs(value) <= 1000;
const point = value => Array.isArray(value) && value.length === 2 && coordinate(value[0]) && coordinate(value[1]);
const utf8 = new TextEncoder();

function all(values, valid) {
  for (const value of values) if (!valid(value)) return false;
  return true;
}

function grid(value, maxCells, valid) {
  if (!isRecord(value) || Object.keys(value).length !== 3 ||
      !Object.hasOwn(value, "width") || !Object.hasOwn(value, "height") || !Object.hasOwn(value, "values")) return false;
  const {width, height, values} = value;
  return Number.isInteger(width) && width >= 1 && width <= 64 &&
    Number.isInteger(height) && height >= 1 && height <= 64 && width * height <= maxCells &&
    Array.isArray(values) && values.length === width * height && all(values, valid);
}

const validators = {
  arrow: value => Array.isArray(value) && value.length === 2 && point(value[0]) && point(value[1]),
  trajectory: value => Array.isArray(value) && value.length >= 2 && value.length <= 128 && all(value, point),
  heatmap: value => grid(value, 1024, Number.isFinite),
  vector_field: value => grid(value, 256, point),
  marker(value) {
    if (!isRecord(value) || !Object.hasOwn(value, "point") || !point(value.point)) return false;
    const hasLabel = Object.hasOwn(value, "label"), {label} = value;
    return Object.keys(value).length === (hasLabel ? 2 : 1) && (!hasLabel ||
      typeof label === "string" && label.length <= 64 &&
      !/[\x00-\x1f\x7f\ud800-\udfff]/u.test(label) && utf8.encode(label).length <= 64);
  },
};

export const isFieldLayerType = type => typeof type === "string" && Object.hasOwn(validators, type);
export const validFieldLayer = (type, value) => isFieldLayerType(type) && validators[type](value);

export function debugTelemetryEntries(telemetry, valid) {
  if (!isRecord(telemetry)) return [];
  return Object.entries(telemetry)
    .filter(([key, entry]) => key.length <= 64 && keyPattern.test(key) &&
      isRecord(entry) && Object.hasOwn(entry, "value") && valid(entry.type, entry.value))
    .sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0)
    .map(([key, {type, value}]) => ({key, type, value}));
}

export function fieldLayerEntries(telemetry) {
  return debugTelemetryEntries(telemetry, validFieldLayer);
}

const ink = "#082b33", debugArrow = "#ff8ee2", debugTrail = "#c3aaff", debugVector = "#78fff1";
const debugMarker = "#ffe28a";
const rasters = new WeakMap();

function heatmaps(ctx, length, width, entries) {
  const grids = [];
  for (const {type, value} of entries) {
    if (type !== "heatmap") continue;
    const {width: cols, height: rows, values} = value;
    const peak = values.reduce((max, v) => Math.max(max, Math.abs(v)), 0);
    if (peak) grids.push({cols, rows, values, peak});
  }
  if (!grids.length) return;
  let raster = rasters.get(ctx);
  if (!raster) {
    const canvas = (ctx.canvas?.ownerDocument ?? document).createElement("canvas");
    raster = {canvas, pixels: canvas.getContext("2d"), image: null};
    rasters.set(ctx, raster);
  }
  const {canvas, pixels} = raster;
  // Each row spans the pitch from negative X. Row zero lies at negative Y.
  ctx.save();
  ctx.globalAlpha *= .38 / grids.length;
  for (const {cols, rows, values, peak} of grids) {
    if (canvas.width !== cols || canvas.height !== rows) {
      canvas.width = cols;
      canvas.height = rows;
      raster.image = null;
    }
    const image = raster.image ??= pixels.createImageData(cols, rows);
    for (let i = 0; i < values.length; ++i) {
      const offset = i * 4, value = values[i] / peak;
      // Zero is transparent. The two hues preserve the sign.
      image.data[offset] = value < 0 ? 145 : 255;
      image.data[offset + 1] = value < 0 ? 133 : 100;
      image.data[offset + 2] = value < 0 ? 255 : 207;
      image.data[offset + 3] = 255 * Math.abs(value);
    }
    pixels.putImageData(image, 0, 0);
    ctx.drawImage(canvas, -length / 2, -width / 2, length, width);
  }
  ctx.restore();
}

function stroke(ctx, color, width) {
  ctx.strokeStyle = color;
  ctx.lineWidth = width;
  ctx.stroke();
}

export function paintFieldArrow(ctx, a, b, color, scale = 1, endRing = true) {
  if (!a || !b) return;
  const dx = b[0] - a[0], dy = b[1] - a[1], distance = Math.hypot(dx, dy);
  if (distance > 0) {
    ctx.beginPath();
    ctx.moveTo(a[0], a[1]);
    ctx.lineTo(b[0], b[1]);
    stroke(ctx, ink + "aa", .12 * scale);
    stroke(ctx, color, .073 * scale);
    const n = Math.min(.32 * scale, .3 * distance), x = dx / distance, y = dy / distance;
    ctx.beginPath();
    ctx.moveTo(b[0], b[1]);
    ctx.lineTo(b[0] - n * (x + .56 * y), b[1] - n * (y - .56 * x));
    ctx.lineTo(b[0] - n * (x - .56 * y), b[1] - n * (y + .56 * x));
    ctx.fillStyle = color;
    ctx.fill();
  }
  if (endRing) {
    ctx.beginPath();
    ctx.arc(b[0], b[1], .205 * scale, 0, Math.PI * 2);
    stroke(ctx, color, .045 * scale);
  }
}

function trajectory(ctx, value, scale) {
  ctx.beginPath();
  ctx.moveTo(value[0][0], value[0][1]);
  for (let i = 1; i < value.length; ++i) ctx.lineTo(value[i][0], value[i][1]);
  stroke(ctx, ink + "b5", .14 * scale);
  stroke(ctx, debugTrail, .082 * scale);
}

function vectorField(ctx, length, width, {width: cols, height: rows, values}, scale) {
  const w = length / cols, h = width / rows;
  const size = Math.min(scale, .7 * Math.min(w, h));
  for (let i = 0; i < values.length; ++i) {
    const [dx, dy] = values[i];
    if (!dx && !dy) continue;
    const x = (i % cols + .5) * w - length / 2;
    const y = (Math.floor(i / cols) + .5) * h - width / 2;
    paintFieldArrow(ctx, [x, y], [x + dx, y + dy], debugVector, size, false);
  }
}

function marker(ctx, {point: [x, y], label}, scale) {
  ctx.beginPath();
  ctx.arc(x, y, .14 * scale, 0, Math.PI * 2);
  stroke(ctx, ink, .09 * scale);
  ctx.fillStyle = debugMarker;
  ctx.fill();
  if (!label) return;
  ctx.save();
  ctx.translate(x, y);
  ctx.scale(1, -1);
  ctx.font = `600 ${.32 * scale}px system-ui, sans-serif`;
  ctx.textAlign = "center";
  ctx.textBaseline = "bottom";
  ctx.strokeStyle = ink;
  ctx.lineWidth = .06 * scale;
  ctx.strokeText(label, 0, -.23 * scale);
  ctx.fillText(label, 0, -.23 * scale);
  ctx.restore();
}

// The caller positions the origin at midfield and uses field metres with +Y up.
export function paintFieldLayers(ctx, field, entries) {
  if (!Array.isArray(entries) || !entries.length) return;
  const {length, width} = field ?? {};
  if (!Number.isFinite(length) || length <= 0 || !Number.isFinite(width) || width <= 0) return;
  const layers = entries.filter(entry => isRecord(entry) && validFieldLayer(entry.type, entry.value));
  if (!layers.length) return;
  const scale = Math.max(1, Math.min(3, length / 22));
  ctx.save();
  heatmaps(ctx, length, width, layers);
  ctx.lineCap = ctx.lineJoin = "round";
  ctx.setLineDash([]);
  for (const {type, value} of layers) {
    if (type === "arrow") paintFieldArrow(ctx, value[0], value[1], debugArrow, scale);
    else if (type === "trajectory") trajectory(ctx, value, scale);
    else if (type === "vector_field") vectorField(ctx, length, width, value, scale);
  }
  for (const {type, value} of layers) if (type === "marker") marker(ctx, value, scale);
  ctx.restore();
}
