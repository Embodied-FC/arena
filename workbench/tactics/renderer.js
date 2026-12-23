import {createHeatModel} from "./model.js";
import {replayHeatInput} from "./field.js";

// Fixed colours across frames and teams; amplify small composite scores.
const ramp = [[12,35,61,85],[13,107,159,165],[16,214,196,200],[251,202,64,218],[255,250,192,235]];
export function intensity(mode, value) {
  return mode === "opportunity" ? Math.min(1, Math.log1p(5000 * value) / Math.log(251))
    : mode === "threat" ? Math.sqrt(value) : value;
}

function color(buffer, i, mode, value) {
  if (mode === "control") {
    buffer[i] = value > 0 ? 25 : 229;
    buffer[i + 1] = value > 0 ? 115 : 56;
    buffer[i + 2] = value > 0 ? 242 : 72;
    buffer[i + 3] = Math.min(140, Math.abs(value) * 105);
    return;
  }
  const t = 4 * intensity(mode, value), k = Math.min(3, Math.floor(t));
  for (let j = 0; j < 4; j++) buffer[i + j] = ramp[k][j] + (ramp[k + 1][j] - ramp[k][j]) * (t - k);
}

// Pixel centres sample the pitch from negative to positive X, positive to negative Y.
export function renderGrid(model, {length, width}, mode) {
  const scale = 180 / Math.max(length, width);
  const cols = mode === "control" ? 88 : Math.max(1, Math.round(scale * length));
  const rows = mode === "control" ? 56 : Math.max(1, Math.round(scale * width));
  const reason = model.reason(mode);
  if (reason) return {cols, rows, pixels: null, peak: null, reason};
  const pixels = new Uint8ClampedArray(cols * rows * 4);
  let peak = null, best = 0, i = 0;
  for (let row = 0; row < rows; row++) {
    const y = (.5 - (row + .5) / rows) * width;
    for (let col = 0; col < cols; col++) {
      const x = ((col + .5) / cols - .5) * length;
      const value = model.value(mode, x, y);
      color(pixels, i, mode, value);
      if (value > best) { best = value; peak = [x, y]; }
      i += 4;
    }
  }
  return {cols, rows, pixels, peak, reason};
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

// Keep the former synchronous entry point available to standalone callers.
export function heatRenderer() {
  const {canvas, upload} = createHeatCanvas();
  let cached;
  return (data, index, side, mode) => {
    const frame = data.frames[index];
    if (cached?.frame === frame && cached.mode === mode && cached.side === side) return cached;
    const model = createHeatModel(replayHeatInput(data, index), side), grid = renderGrid(model, data.field, mode);
    upload(grid);
    cached = {frame, canvas, mode, side, model, peak: grid.peak, reason: grid.reason};
    return cached;
  };
}
