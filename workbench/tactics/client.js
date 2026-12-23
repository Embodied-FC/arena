import {heatSnapshot} from "./field.js";
import {createHeatModel} from "./model.js";
import {createHeatCanvas} from "./renderer.js";

const moduleWorker = () => new Worker(new URL("./worker.js", import.meta.url), {type: "module"});
const sameLayer = (a, b) => a && b && a.mode === b.mode && a.side === b.side && a.context === b.context;

// A single worker request can be in flight. During playback keep only the
// newest pending frame and the latest completed surface for this layer.
export function createHeatClient(onUpdate, {intervalMs = 125, createWorker = moduleWorker} = {}) {
  let worker, canvas, desired, pending, inFlight, surface, error;
  let timer = null, lastStart = -Infinity, epoch = 0, id = 0, revision = 0;

  function stop() {
    if (timer !== null) clearTimeout(timer);
    timer = null;
    worker?.terminate();
    worker = pending = inFlight = undefined;
    lastStart = -Infinity;
  }
  function clear() {
    stop();
    canvas?.clear();
    canvas = desired = surface = error = undefined;
    epoch++;
  }
  function failed(cause) {
    stop();
    canvas?.clear();
    canvas = surface = undefined;
    error = cause instanceof Error ? cause : new Error("无法计算战术热图");
    onUpdate?.();
  }
  function schedule() {
    if (!pending || inFlight || timer !== null || error) return;
    timer = setTimeout(start, Math.max(0, intervalMs - (performance.now() - lastStart)));
  }
  function start() {
    timer = null;
    if (!pending) return;
    try {
      if (!worker) {
        worker = createWorker();
        const connection = worker;
        worker.onmessage = ({data}) => {
          if (worker !== connection || inFlight?.id !== data.id) return;
          const {input, snapshot, side, mode, key, epoch: sentEpoch} = inFlight;
          inFlight = undefined;
          if (sentEpoch === epoch) {
            const {grid} = data;
            canvas ??= createHeatCanvas();
            canvas.upload(grid);
            surface = {
              canvas: canvas.canvas, mode, side, input, frame: input.frame, key,
              model: createHeatModel(snapshot, side), peak: grid.peak, reason: grid.reason,
              revision: ++revision,
            };
            if (pending?.key === key) pending = undefined;
            onUpdate?.(surface);
          }
          schedule();
        };
        worker.onerror = event => {
          if (worker === connection) failed(event.error);
        };
      }
      inFlight = pending;
      pending = undefined;
      inFlight.snapshot = heatSnapshot(inFlight.input);
      inFlight.id = ++id;
      const {snapshot: input, side, mode} = inFlight;
      lastStart = performance.now();
      worker.postMessage({id, input, side, mode});
    } catch (cause) {
      failed(cause);
    }
  }
  function render(input, side, mode, {key = input, context} = {}) {
    const request = {input, side, mode, key, context};
    if (!sameLayer(desired, request)) {
      epoch++;
      surface = undefined;
    } else if (desired.key === key) return surface ?? null;
    desired = pending = {...request, epoch};
    schedule();
    return surface ?? null;
  }
  return {render, clear, get error() { return error; }};
}
