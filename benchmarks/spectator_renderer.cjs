// Usage: node benchmarks/spectator_renderer.cjs 'http://127.0.0.1:8798/watch#TOKEN'
// Capture one authorized trajectory; replay the same full pitch for every quality.
const { chromium } = require("playwright");

async function benchmark(token) {
  const [{ Arena }, { readPoses, atTime }, { preferences }] = await Promise.all([
    import("/arena.js"), import("/timeline.js"), import("/settings.js"),
  ]);
  const response = await fetch("/api/match/state", { headers: { Authorization: `Bearer ${token}` } });
  if (!response.ok) throw Error(`Match state unavailable: HTTP ${response.status}`);
  const { game, phase, paused } = await response.json();
  if (!game || phase !== "play" || paused) throw Error("Start an active Three.js match first");
  const frames = [];
  const capture = new AbortController();
  const timeout = setTimeout(() => capture.abort(), 15000);
  const duration = 5;
  try {
    await readPoses(token, capture.signal, frame => {
      frames.push(frame);
      if (frame.sim_time - frames[0].sim_time >= duration) capture.abort();
    });
  } catch (error) {
    if (!capture.signal.aborted || !frames.length || frames.at(-1).sim_time - frames[0].sim_time < duration) throw error;
  } finally {
    clearTimeout(timeout);
  }
  const samples = [];
  let gpu;
  for (const quality of ["lite", "balanced", "high", "auto"]) {
    const timings = [];
    const options = { ...preferences, quality, fps: 60 };
    await new Promise((resolve, reject) => {
      const deadline = setTimeout(() => reject(Error("Render timeout")), 20000);
      let first, last;
      const scene = new Arena(document.body, () => {
        if (scene.status === "error") return reject(Error(scene.detail));
        const now = scene.lastDraw;
        first ??= now;
        const elapsed = (now - first - 1500) / 1000;
        scene.replay = atTime(frames, frames[0].sim_time + Math.max(0, elapsed));
        if (elapsed < 0) return;
        if (last !== undefined) timings.push(now - last);
        last = now;
        if (elapsed < duration) return;
        const gl = scene.renderer.getContext();
        const debug = gl.getExtension("WEBGL_debug_renderer_info");
        gpu = debug ? gl.getParameter(debug.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
        timings.sort((a, b) => a - b);
        samples.push({
          quality, frames: timings.length,
          fps: +(1000 * timings.length / timings.reduce((a, b) => a + b, 0)).toFixed(1),
          p95IntervalMs: +timings[Math.ceil(.95 * timings.length) - 1].toFixed(1),
          backing: [scene.canvas.width, scene.canvas.height],
          lastDrawCalls: scene.renderer.info.render.calls,
          lastTriangles: scene.renderer.info.render.triangles,
        });
        clearTimeout(deadline);
        scene.detach();
        resolve();
      }, options);
      scene.attach(token, game);
      scene.replay = frames[0];
    });
  }
  return { gpu, view: "broadcast", viewport: [innerWidth, innerHeight], dpr: devicePixelRatio,
    robots: Object.keys(game.teams).length, duration, poseSamples: frames.length, samples };
}

(async () => {
  const watch = new URL(process.argv[2]);
  const token = watch.hash.slice(1);
  if (!token) throw Error("Supply the authorized /watch link including its fragment");
  const url = new URL("/renderer-benchmark", watch);
  const browser = await chromium.launch({ channel: "chrome" });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 780 }, deviceScaleFactor: 2 });
    await page.route(url.href, route => route.fulfill({
      contentType: "text/html",
      body: '<!doctype html><link rel="stylesheet" href="/game.css"><body style="margin:0">',
    }));
    await page.goto(url.href);
    console.log(JSON.stringify({ chrome: browser.version(), ...await page.evaluate(benchmark, token) }, null, 2));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
