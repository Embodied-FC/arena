import { drawNumbers, fullPitchHeight, frameStudio, renderSize } from "/scene.js";

export function mountFilament(host, overlay, { filament_url, camera_distance, field }, report, settings) {
  if (!window.crossOriginIsolated || typeof SharedArrayBuffer === "undefined") {
    report("请从本机工作台地址打开 3D 画面", false);
    return;
  }
  const ctx = overlay.getContext("2d");
  let iframe, viewport, frameAt, started, failed, frame, moved;
  let camera = "broadcast";
  const fit = new ResizeObserver(layout);
  fit.observe(host.parentElement);
  function configure() {
    overlay.hidden = camera === "free" || !settings.numbers;
    layout();
  }
  function layout() {
    if (!iframe || failed) return;
    const { clientWidth: w, clientHeight: h } = host.parentElement;
    if (!w || !h) return;
    const full = fullPitchHeight(w, h, field.length / 2, field.width / 2, camera_distance,
      field.goal_width, field.goal_height, field.goal_depth);
    const tracking = camera === "ball";
    const desired = tracking ? Math.max(full * 2.4, h * 1.5) : full;
    const size = renderSize(desired, Math.max(1.65, w / desired + .06), 1,
      settings.resolutionScale / 100, devicePixelRatio || 1);
    if (iframe.style.width !== `${size.width}px` || iframe.style.height !== `${size.height}px`) {
      Object.assign(iframe.style, { width: `${size.width}px`, height: `${size.height}px` });
    }
    if (viewport?.cssWidth !== size.width || viewport.cssHeight !== size.height) return;
    const mapping = frameStudio(host, viewport, w, h, desired, camera_distance, tracking ? frame?.ball : null);
    if (overlay.hidden || !frame) return;
    const dpr = Math.min(devicePixelRatio || 1, 2);
    if (overlay.width !== Math.round(w * dpr) || overlay.height !== Math.round(h * dpr)) {
      overlay.width = Math.round(w * dpr);
      overlay.height = Math.round(h * dpr);
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    drawNumbers(ctx, mapping, frame.robots);
  }
  function setCamera(mode) {
    camera = mode;
    host.style.pointerEvents = mode === "free" ? "auto" : "none";
    // Only a modified native orbit needs a fresh Studio camera calibration.
    if (mode !== "free" && moved) load();
    else configure();
  }
  function load() {
    iframe?.remove();
    viewport = frame = null;
    frameAt = 0;
    failed = moved = false;
    started = performance.now();
    iframe = document.createElement("iframe");
    iframe.title = "Filament 全场画面";
    iframe.src = filament_url;
    iframe.tabIndex = -1;
    iframe.onload = () => {
      for (const event of ["pointerdown", "wheel", "keydown"]) {
        iframe.contentWindow.addEventListener(event, () => { moved = true; }, { capture: true, once: true });
      }
    };
    host.replaceChildren(iframe);
    host.hidden = false;
    configure();
    report("正在加载 Filament 球场…", false);
  }
  window.addEventListener("message", ({ origin, source, data }) => {
    if (source !== iframe?.contentWindow || origin !== location.origin || failed) return;
    if (data?.type === "studio-viewport") {
      viewport = data;
      layout();
    } else if (data?.type === "studio-frame" && data.frame.robots && Object.keys(data.frame.robots).length) {
      frameAt = performance.now();
      frame = data.frame;
      if (camera !== "free") layout();
      report("", false);
    } else if (data?.type === "studio-filament") {
      if (data.status === "error") {
        failed = true;
        iframe.remove();
        report(data.error, true);
      } else if (data.status === "reconnecting") {
        report("3D 画面正在重连", false);
      }
    }
  });
  // Keep score/referee polling independent from renderer liveness.
  setInterval(() => {
    if (failed || document.hidden) return;
    if (frameAt && performance.now() - frameAt > 4000) report("3D 画面已中断", true);
    else if (!frameAt && performance.now() - started > 20000) report("3D 球场加载较慢", true);
  }, 1000);
  load();
  return { retry: load, setCamera, configure };
}
