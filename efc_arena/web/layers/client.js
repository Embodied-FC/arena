import {validFieldLayer} from "./field-layers.js";
import {matchSnapshot, seatSnapshot} from "./field.js";
import {createHeatCanvas, gridSize, renderGrid} from "./renderer.js";
import {MAX_DRAW_BYTES, MAX_DRAW_ENTRIES, WORKER_SCRIPT} from "./worker.js";

// The offline exporter hashes this exact inline script into its page policy.
const FRAME_SCRIPT = String.raw`(() => {
  "use strict";
  addEventListener("message", event => {
    if (event.source !== parent || event.data?.type !== "efc-analysis" || event.ports.length !== 2) return;
    const [channel, control] = event.ports;
    let worker, url, stopped = false;
    function stop() {
      if (stopped) return;
      stopped = true;
      worker?.terminate();
      if (url) URL.revokeObjectURL(url);
      control.postMessage("stopped");
      control.close();
    }
    function fail() {
      control.postMessage("error");
      stop();
    }
    addEventListener("pagehide", stop, {once: true});
    control.onmessage = stop;
    try {
      url = URL.createObjectURL(new Blob([event.data.script], {type: "text/javascript"}));
      worker = new Worker(url);
      worker.onerror = error => { error.preventDefault(); fail(); };
      worker.postMessage(null, [channel]);
    } catch {
      channel.close();
      fail();
    }
  }, {once: true});
})();`;
const FRAME_POLICY = "default-src 'none'; script-src 'unsafe-inline' blob:; worker-src blob:; connect-src 'none'";
const MAX_SOURCE = 128 * 1024, MAX_PROFILES = 32 * 64 * 1024, MAX_SNAPSHOT = 64 * 1024;
const LAYER_PALETTES = new Set(["signed", "linear", "log", "sqrt"]);
const LAYER_INPUTS = new Set(["match", "observation", "telemetry"]);
const utf8Length = text => new TextEncoder().encode(text).length;

function createSandbox() {
  const iframe = document.createElement("iframe"), channel = new MessageChannel(), control = new MessageChannel();
  iframe.hidden = true;
  iframe.setAttribute("sandbox", "allow-scripts");
  iframe.srcdoc = `<!doctype html><meta http-equiv="Content-Security-Policy" content="${FRAME_POLICY}"><script>${FRAME_SCRIPT}</script>`;
  let closed = false, sent = false, removalTimer;
  const fail = () => connection.onerror?.(new Error("无法启动分析插件沙箱"));
  function removeFrame() {
    clearTimeout(removalTimer);
    control.port1.close();
    iframe.remove();
  }
  const connection = {
    postMessage: message => channel.port1.postMessage(message),
    terminate() {
      if (closed) return;
      closed = true;
      channel.port1.close();
      if (sent) {
        // Let the iframe terminate its Worker before discarding the owner.
        control.port1.postMessage("stop");
        removalTimer = setTimeout(removeFrame, 250);
      } else {
        channel.port2.close();
        control.port2.close();
        removeFrame();
      }
    },
  };
  channel.port1.onmessage = event => { if (!closed) connection.onmessage?.(event); };
  channel.port1.onmessageerror = fail;
  control.port1.onmessage = ({data}) => {
    if (data === "stopped") removeFrame();
    else if (!closed) fail();
  };
  iframe.addEventListener("load", () => {
    if (closed) return;
    try {
      iframe.contentWindow.postMessage({type: "efc-analysis", script: WORKER_SCRIPT}, "*", [channel.port2, control.port2]);
      sent = true;
    } catch {
      fail();
    }
  }, {once: true});
  (document.body ?? document.documentElement).append(iframe);
  return connection;
}

function selection(plugin, mode, overrides) {
  const layers = plugin?.manifest?.layers;
  const layer = Array.isArray(layers) && layers.find(candidate => candidate?.id === mode);
  if (!layer) return null;
  const {input: channel = "match", output = "heatmap"} = layer;
  if (!LAYER_INPUTS.has(channel) || (output !== "draw" && output !== "heatmap")) return null;
  if (output === "heatmap" && (!LAYER_PALETTES.has(layer.palette) || !Number.isFinite(layer.min) ||
      !Number.isFinite(layer.max) || layer.min >= layer.max)) return null;
  const parameters = Object.fromEntries(Object.entries(plugin.manifest.parameters ?? {}).map(([name, rule]) => {
    const value = overrides?.[name] ?? plugin.parameters?.[name];
    return [name, Number.isFinite(value) && value >= rule.min && value <= rule.max ? value : rule.default];
  }));
  return {layer, channel, output, parameters, parameterKey: JSON.stringify(parameters)};
}

const sameLayer = (a, b) => a && a.mode === b.mode && a.side === b.side && a.context === b.context &&
  a.plugin === b.plugin && a.scale === b.scale && a.parameterKey === b.parameterKey &&
  a.channel === b.channel && a.output === b.output && a.generation === b.generation &&
  a.seat?.robot_id === b.seat?.robot_id;

function drawEntries(json) {
  if (typeof json !== "string" || json.length > MAX_DRAW_BYTES || utf8Length(json) > MAX_DRAW_BYTES) {
    throw new Error("分析插件返回了无效或过大的图形");
  }
  const entries = JSON.parse(json);
  if (!Array.isArray(entries) || entries.length > MAX_DRAW_ENTRIES) {
    throw new Error("分析插件返回了无效或过多的图形");
  }
  return entries.filter(entry => entry && validFieldLayer(entry.type, entry.value))
    .map(({type, value}) => ({type, value}));
}

// Keep one job in flight and only the most recent queued frame. A different
// selection owns a new sandbox, so it never waits on the obsolete asset job.
export function createLayerClient(onUpdate, {intervalMs = 125, timeoutMs = 2000, createWorker = createSandbox} = {}) {
  let worker, canvas, desired, pending, inFlight, surface, error;
  let timer = null, deadline = null, lastStart = -Infinity, revision = 0, nextId = 0;

  function clear() {
    clearTimeout(timer);
    clearTimeout(deadline);
    timer = deadline = null;
    worker?.terminate();
    canvas?.clear();
    worker = canvas = desired = pending = inFlight = surface = error = undefined;
    lastStart = -Infinity;
  }
  function failed(cause) {
    const selection = desired;
    clear();
    desired = selection;
    error = cause instanceof Error ? cause : new Error("无法计算分析图层");
    onUpdate?.(null);
  }
  function schedule() {
    if (!pending || inFlight || timer !== null || error) return;
    timer = setTimeout(start, Math.max(0, intervalMs - (performance.now() - lastStart)));
  }
  function receive(message) {
    if (!message || typeof message !== "object") return failed(new Error("分析插件返回了无效结果"));
    const {id, reason, values, draw, error: failedJob} = message;
    const job = inFlight;
    if (failedJob) return failed(new Error("分析插件执行失败"));
    if (!job || job.id !== id) return;
    try {
      const {input, seat, side, mode, key, layer, scale, size, output} = job;
      if (reason !== undefined && (typeof reason !== "string" || reason.length > 400)) {
        throw new Error("分析插件返回了无效说明");
      }
      const identity = {mode, side, frame: seat || output === "draw" ? {t: seat?.t ?? input.frame.t} : input.frame, key};
      if (output === "draw") {
        const entries = reason ? [] : drawEntries(draw);
        surface = {...identity, entries, reason: reason || (entries.length ? "" : "当前帧没有可绘制图形")};
      } else {
        if (!reason && (!(values instanceof Float64Array) || values.length !== size.rows * size.cols)) {
          throw new Error("分析插件返回了无效的网格");
        }
        const field = seat?.field ?? input.field;
        const {cols, rows, pixels, peak, reason: notice, range, sample} = renderGrid({values, reason}, size, field, layer, scale);
        canvas ??= createHeatCanvas();
        canvas.upload({cols, rows, pixels});
        surface = {...identity, ...(!seat && {input}), canvas: canvas.canvas, peak, reason: notice, range, sample};
      }
      surface.revision = ++revision;
    } catch (cause) {
      return failed(cause);
    }
    clearTimeout(deadline);
    deadline = null;
    inFlight = undefined;
    schedule();
    onUpdate?.(surface);
  }
  function start() {
    timer = null;
    if (!pending) return;
    try {
      const job = pending;
      const {input, seat, side, mode, plugin, parameters, output} = job;
      const snapshot = seat ?? matchSnapshot(input);
      if (utf8Length(JSON.stringify(snapshot)) > MAX_SNAPSHOT) throw new Error("场上数据超过分析插件限制");
      const size = output === "heatmap" ? gridSize(snapshot.field) : undefined;
      if (!worker) {
        const {source} = plugin;
        const profiles = seat ? undefined : plugin.profiles ?? {};
        if (typeof source !== "string" || utf8Length(source) > MAX_SOURCE ||
            (profiles !== undefined && utf8Length(JSON.stringify(profiles)) > MAX_PROFILES)) {
          throw new Error("分析插件资源无效或超过限制");
        }
        worker = createWorker();
        const connection = worker;
        worker.onmessage = ({data}) => { if (worker === connection) receive(data); };
        worker.onerror = cause => { if (worker === connection) failed(cause); };
        worker.postMessage(profiles === undefined ? {source, parameters} : {source, parameters, profiles});
      }
      const id = ++nextId;
      inFlight = {...job, id, size};
      pending = undefined;
      lastStart = performance.now();
      deadline = setTimeout(() => failed(new Error("分析插件计算超时")), timeoutMs);
      worker.postMessage({id, input: snapshot, side, mode, output, ...size});
    } catch (cause) {
      failed(cause);
    }
  }
  function render(input, side, mode, {key, context, plugin, parameters, scale = "fixed", seat} = {}) {
    const selected = selection(plugin, mode, parameters);
    if (selected && input && typeof key === "string") {
      const scoped = selected.channel === "match" ? null : seatSnapshot(input, seat, selected.channel);
      const team = scoped?.team ?? side;
      if ((selected.channel === "match" || scoped) && (team === 1 || team === 2)) {
        const request = {...selected, input: scoped ? null : input, seat: scoped, side: team, mode, key,
          context, plugin, scale, generation: input.frame?.generation};
        if (!sameLayer(desired, request) || (scoped && scoped.t < desired?.seat?.t)) clear();
        else if (desired.key === key || error) return surface ?? null;
        desired = request;
        // A seek can return to the in-flight frame while another frame is queued.
        pending = key === inFlight?.key ? undefined : request;
        schedule();
        return surface ?? null;
      }
    }
    if (desired) clear();
    return null;
  }
  return {render, clear, get error() { return error; }};
}
