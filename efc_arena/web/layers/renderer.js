const ramp = [[12, 35, 61, 85], [13, 107, 159, 165], [16, 214, 196, 200], [251, 202, 64, 218], [255, 250, 192, 235]];
const clamp = (n, min, max) => Math.max(min, Math.min(max, n));

export function gridSize({length, width}) {
  if (![length, width].every(n => Number.isFinite(n) && n > 0)) throw new Error("无效的热图场地尺寸");
  const long = Math.max(length, width);
  return {cols: Math.max(1, Math.round(length / long * 144)), rows: Math.max(1, Math.round(width / long * 144))};
}

function color(pixels, i, palette, value, min, max) {
  if (palette === "signed") {
    const blue = value > 0;
    pixels[i] = blue ? 25 : 229;
    pixels[i + 1] = blue ? 115 : 56;
    pixels[i + 2] = blue ? 242 : 72;
    const magnitude = blue ? max : -min;
    pixels[i + 3] = 140 * (magnitude > 0 ? clamp(Math.abs(value) / magnitude, 0, 1) : Number(value !== 0));
    return;
  }
  let t = value <= min ? 0 : value >= max ? 1 : Number.isFinite(max - min)
    ? (value - min) / (max - min) : (value / 2 - min / 2) / (max / 2 - min / 2);
  if (palette === "log") t = Math.log1p(250 * t) / Math.log1p(250);
  else if (palette === "sqrt") t = Math.sqrt(t);
  t *= 4;
  const k = Math.min(3, Math.floor(t));
  for (let j = 0; j < 4; j++) pixels[i + j] = ramp[k][j] + (ramp[k + 1][j] - ramp[k][j]) * (t - k);
}

function sampleGrid(values, {cols, rows}, {length, width}, x, y) {
  if (!Number.isFinite(x) || !Number.isFinite(y) || Math.abs(x) > length / 2 || Math.abs(y) > width / 2) return null;
  const col = clamp((x / length + .5) * cols - .5, 0, cols - 1);
  const row = clamp((.5 - y / width) * rows - .5, 0, rows - 1);
  const c = Math.floor(col), r = Math.floor(row);
  const dx = col - c, dy = row - r;
  const base = r * cols + c;
  const weights = [[base, (1 - dx) * (1 - dy)], [base + 1, dx * (1 - dy)],
    [base + cols, (1 - dx) * dy], [base + cols + 1, dx * dy]];
  let value = 0;
  for (const [i, weight] of weights) {
    if (!weight) continue;
    if (!Number.isFinite(values[i])) return null;
    value += values[i] * weight;
  }
  return Number.isFinite(value) ? value : null;
}

export function renderGrid({values, reason}, size, field, layer, scale) {
  const {cols, rows} = size;
  const fixed = [layer.min, layer.max];
  if (reason) return {...size, pixels: null, peak: null, reason, range: fixed, sample: () => null};
  let min = Infinity, max = -Infinity, best = -1;
  for (let i = 0; i < values.length; i++) {
    const value = values[i];
    if (!Number.isFinite(value)) continue;
    if (value > max) { max = value; best = i; }
    if (value < min) min = value;
  }
  if (best < 0) return {...size, pixels: null, peak: null, reason: "当前帧没有有效数值", range: fixed, sample: () => null};
  let range = fixed;
  if (scale === "auto") {
    if (layer.palette === "signed") {
      const extent = Math.max(Math.abs(min), Math.abs(max));
      if (extent > 0) range = [-extent, extent];
    } else if (min < max) range = [min, max];
  }
  const pixels = new Uint8ClampedArray(values.length * 4);
  for (let i = 0; i < values.length; i++) {
    if (Number.isFinite(values[i])) color(pixels, i * 4, layer.palette, values[i], ...range);
  }
  const {length, width} = field;
  const peak = [((best % cols + .5) / cols - .5) * length, (.5 - (Math.floor(best / cols) + .5) / rows) * width];
  return {...size, pixels, peak, reason: "", range, sample: (x, y) => sampleGrid(values, size, field, x, y)};
}

export function createHeatCanvas() {
  const canvas = document.createElement("canvas"), ctx = canvas.getContext("2d");
  let image;
  function upload({cols, rows, pixels}) {
    if (canvas.width !== cols || canvas.height !== rows) {
      canvas.width = cols;
      canvas.height = rows;
      image = null;
    }
    if (pixels) {
      image ??= ctx.createImageData(cols, rows);
      image.data.set(pixels);
      ctx.putImageData(image, 0, 0);
    } else ctx.clearRect(0, 0, cols, rows);
  }
  function clear() {
    canvas.width = canvas.height = 0;
    image = null;
  }
  return {canvas, upload, clear};
}
