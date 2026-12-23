// Runs inside the pinned Studio 4.1 iframe, before Emscripten initializes.
(() => {
  const base = location.pathname;
  // Same-origin by construction (the match gateway serves the iframe). The
  // child RAF runs after its parent's RAF. An asynchronous postMessage here
  // would present the new mesh with the previous parent canvas for one paint.
  const post = packet => {
    if (window.frameElement) parent.dispatchEvent(new parent.MessageEvent("message",
      {data: packet, origin: location.origin, source: window}));
  };
  const status = (status, error) => post({type: "studio-filament", status, error});
  const decoder = new TextDecoder();
  let active, pending, delivered, applied, viewport, reportedView;
  let modelCRC = 0, drewScene = false, ready = false;

  function readHUD(bytes) {
    const d = new DataView(bytes);
    if (d.byteLength < 12 || d.getUint32(0, true) !== 0x53574a4d ||
        d.getUint16(4, true) !== 1) throw Error("无效的 Studio 比赛帧");
    const count = d.getUint16(6, true);
    for (let i = 0, pos = 12; i < count && pos + 8 <= d.byteLength; i++) {
      const tag = d.getUint32(pos, true), size = d.getUint32(pos + 4, true);
      pos += 8;
      if (pos + size > d.byteLength) break;
      if (tag === 0x31445548) { // "HUD1", part of the same MJWS physics payload.
        return {crc: d.getUint32(8, true),
          frame: JSON.parse(decoder.decode(new Uint8Array(bytes, pos, size)))};
      }
      pos += size;
    }
    throw Error("Studio 比赛帧缺少 HUD1 数据");
  }

  try {
    if (localStorage.getItem("mjwv_fps_cap") === null) localStorage.setItem("mjwv_fps_cap", "30");
  } catch (_) {}
  const fetchOriginal = window.fetch.bind(window);
  window.fetch = (input, opts) => fetchOriginal(
    typeof input === "string" && /^\/model(?:\?|$)/.test(input)
      ? base + input.slice(1) : input, opts);

  const NativeSocket = window.WebSocket;
  window.WebSocket = class extends NativeSocket {
    constructor(address, ...rest) {
      const url = new URL(address, location.href), state = url.pathname === "/state";
      if (state || url.pathname === "/ui") url.pathname = base + url.pathname.slice(1);
      super(url.href, ...rest);
      if (!state) return;
      active = this;
      this.addEventListener("message", event => {
        if (typeof event.data === "string") return; // Native roster and liveness.
        event.stopImmediatePropagation();
        if (this !== active || this.readyState !== NativeSocket.OPEN) return;
        // Studio's server allows a window of unacked packets. Replace any
        // unsubmitted packet with the newest, returning its flow-control slot.
        if (pending) super.send("state_ack");
        pending = event;
      });
      this.addEventListener("close", () => {
        if (this !== active) return;
        active = pending = delivered = applied = null;
        ready = false;
        status("reconnecting");
      });
    }
    send(data) {
      // Studio may finish polling the previous socket during a reconnect.
      if (this.readyState >= NativeSocket.CLOSING) return;
      // Session::Update ACKs when WASM actually polls this packet. In the
      // same loop Studio pops one state, applies qpos and renders the scene.
      if (this === active && data === "state_ack" && delivered) {
        applied = delivered.crc === modelCRC ? delivered : null;
        delivered = null;
      }
      return super.send(data);
    }
  };

  // The scene pass covers the full width above Studio's bottom bar. The UI
  // pass uses the whole framebuffer; shadow and postprocessing passes use
  // their own targets. Observe the scene rect actually issued to WebGL.
  const canvas = Module.canvas, getContext = canvas.getContext.bind(canvas);
  let observedGL;
  canvas.getContext = (...args) => {
    const gl = getContext(...args);
    if (gl && gl !== observedGL && typeof gl.viewport === "function") {
      observedGL = gl;
      const nativeViewport = gl.viewport.bind(gl);
      gl.viewport = (x, y, w, h) => {
        const width = gl.drawingBufferWidth, height = gl.drawingBufferHeight;
        if (!gl.isContextLost() && x === 0 && y > 0 && w === width && y + h === height) {
          drewScene = true;
          const cssWidth = canvas.clientWidth, cssHeight = canvas.clientHeight;
          if (!viewport || viewport.width !== width || viewport.height !== height ||
              viewport.view[1] !== y || viewport.cssWidth !== cssWidth || viewport.cssHeight !== cssHeight) {
            viewport = {type: "studio-viewport", width, height, cssWidth, cssHeight, view: [x, y, w, h]};
          }
        }
        return nativeViewport(x, y, w, h);
      };
    }
    return gl;
  };

  Module.preMainLoop = () => {
    drewScene = false;
    // A capped native loop can return without polling. Keep its outstanding
    // packet until its real ACK, so it never queues two frames for one draw.
    if (!pending || delivered || !active?.onmessage || !modelCRC) return;
    const event = pending;
    pending = null;
    try {
      delivered = readHUD(event.data);
      active.onmessage(event);
    } catch (error) {
      status("error", String(error));
    }
  };
  Module.postMainLoop = () => {
    if (!drewScene) return;
    if (viewport !== reportedView) { post(viewport); reportedView = viewport; }
    if (applied && active) {
      post({type: "studio-frame", frame: applied.frame});
      applied = null;
      if (!ready) { ready = true; status("ready"); }
    }
  };
  const init = Module.onRuntimeInitialized;
  Module.onRuntimeInitialized = async () => {
    const parse = Module.parseModelBuffer;
    Module.parseModelBuffer = (...args) => {
      modelCRC = parse(...args) >>> 0;
      if (!modelCRC) status("error", "Filament 未能加载球场模型");
      return modelCRC;
    };
    try { await init(); } catch (error) { status("error", String(error)); }
  };
  Module.onAbort = error => status("error", String(error));
  window.addEventListener("error", event => status("error", event.message || "Filament 启动失败"));
  Module.printErr = (...args) => {
    console.error(...args);
    if (args.some(text => /FATAL: uncaught|failed to allocate WASM buffer|could not download model/.test(text))) {
      status("error", "Filament 无法继续渲染");
    }
  };
  canvas.addEventListener("webglcontextcreationerror", () => status("error", "无法创建 WebGL 上下文"));
  canvas.addEventListener("webglcontextlost", () => status("error", "WebGL 上下文已断开"));
})();
