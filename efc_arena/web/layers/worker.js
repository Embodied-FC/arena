// Classic worker source. The sandbox loads the asset as a separate Blob script;
// it never interpolates asset text into its own runtime or the iframe markup.
export const MAX_DRAW_ENTRIES = 32, MAX_DRAW_BYTES = 64 * 1024;

export const WORKER_SCRIPT = String.raw`(() => {
  "use strict";
  const loadScript = self.importScripts.bind(self);
  const objectURL = URL.createObjectURL.bind(URL), releaseURL = URL.revokeObjectURL.bind(URL);
  const WorkerBlob = Blob, Grid = Float64Array, finite = Number.isFinite;
  const dataOf = Function.call.bind(Object.getOwnPropertyDescriptor(MessageEvent.prototype, "data").get);
  const prefix = Function.call.bind(String.prototype.slice);
  const array = Array.isArray, stringify = JSON.stringify;
  const encode = TextEncoder.prototype.encode.bind(new TextEncoder());
  const byteLength = Function.call.bind(Object.getOwnPropertyDescriptor(
    Object.getPrototypeOf(Uint8Array.prototype), "byteLength").get);
  const maxDrawEntries = ${MAX_DRAW_ENTRIES}, maxDrawBytes = ${MAX_DRAW_BYTES};

  function drawJSON(drawing) {
    if (drawing == null) return "[]";
    if (!array(drawing)) throw new Error();
    let json = "", bytes = 2;
    // Bound the message before structured cloning anything out of the worker.
    // The receiving client validates the values with the Debug Draw contract.
    for (let i = 0; i < maxDrawEntries && i < drawing.length; i++) {
      try {
        const item = drawing[i];
        const type = item?.type;
        if (typeof type !== "string" || type.length > 16) continue;
        const value = stringify(item.value);
        if (value === undefined || value.length > maxDrawBytes) continue;
        const entry = '{"type":' + stringify(type) + ',"value":' + value + '}';
        const size = byteLength(encode(entry)) + (json ? 1 : 0);
        if (bytes + size > maxDrawBytes) continue;
        json += (json ? "," : "") + entry;
        bytes += size;
      } catch {
        // An unrepresentable entry does not hide the other shapes.
      }
    }
    return "[" + json + "]";
  }

  self.onmessage = event => {
    self.onmessage = null;
    const port = event.ports[0];
    const send = port.postMessage.bind(port);
    let createModel, parameters, profiles;

    // The asset has no access to the protocol port. Remove other messaging
    // entry points, including the global channel back to the iframe.
    for (const name of ["postMessage", "Worker", "SharedWorker", "BroadcastChannel"]) {
      for (let target = self; target; target = Object.getPrototypeOf(target)) {
        if (Object.hasOwn(target, name)) Reflect.deleteProperty(target, name);
      }
    }

    port.onmessage = event => {
      const job = dataOf(event);
      try {
        if (!createModel) {
          const url = objectURL(new WorkerBlob([job.source], {type: "text/javascript"}));
          try { loadScript(url); } finally { releaseURL(url); }
          if (typeof self.createModel !== "function") throw new Error();
          createModel = self.createModel;
          ({parameters, profiles} = job);
          return;
        }
        const {id, input, side, mode, output, cols, rows} = job;
        const model = profiles === undefined
          ? createModel(input, side, parameters)
          : createModel(input, side, parameters, profiles);
        const reason = model.reason === undefined ? "" : model.reason(mode);
        if (typeof reason !== "string") throw new Error();
        if (reason) {
          send({id, reason: prefix(reason, 0, 400)});
          return;
        }
        if (output === "draw") {
          send({id, draw: drawJSON(model.draw(mode))});
          return;
        }
        const {length, width} = input.field;
        const values = new Grid(rows * cols);
        for (let row = 0; row < rows; row++) {
          const y = (.5 - (row + .5) / rows) * width;
          for (let col = 0; col < cols; col++) {
            const x = ((col + .5) / cols - .5) * length;
            const value = model.value(mode, x, y);
            values[row * cols + col] = finite(value) ? value : 0 / 0;
          }
        }
        send({id, values});
      } catch {
        send({error: true});
      }
    };
  };
})();`;
