// Live and instant replay share one field overlay. The panel owns layer choices;
// this view owns the displayed timeline, the panel shell and point picking.
export function mountLayerView({ field, getScene, makeFlat, inspectPose, pauseReplay, makePanel, getPlugin, getDebug, onDebugDemand }) {
  const $ = id => document.getElementById(id);
  const toggle = $("layers-toggle"), shell = $("layers-panel"), canvas = $("tactical-flat");
  const dimension = $("tactical-dimension"), inspect = $("tactical-inspect"), clear = $("tactical-clear");
  const label = $("tactical-frame");
  const panel = makePanel($("layers-content"), paint);
  let live, replay, frozen, marker, flat, renderer, surface, down, debugEpoch, renderedSeat;
  let preferFlat = false, inspecting = false;

  function release() {
    if (frozen?.scene) {
      frozen.scene.inspectionPose = null;
      frozen.scene.snap = true;
    }
    inspecting = false;
    frozen = null;
    marker = null;
  }
  function freeze() {
    const scene = getScene();
    const pose = scene?.status === "ready" && scene.latest;
    const captured = pose && inspectPose(live, pose);
    const input = captured || {snapshot: live.snapshot, map: {...live.map, replay: true}};
    if (captured) scene.inspectionPose = pose;
    frozen = {
      scene: captured ? scene : null,
      input: {...input, context: {}, paused: true},
      debug: getDebug(null, input.snapshot.frame),
    };
  }
  function clearSurface() {
    renderer?.setTacticalSurface?.(null, {immediate: true});
    renderer = surface = null;
  }
  function paint() {
    if (document.hidden) return;
    const primary = getScene();
    const liveFrame = live?.snapshot.frame;
    const pose = !preferFlat && !primary?.tactical2d && primary?.status === "ready" ? primary.frame : null;
    // The state poll can lead the pose stream. In 3D, a sample must belong to
    // both the field snapshot and the already displayed pose.
    const displayed = pose && liveFrame ? {
      generation: pose.generation === liveFrame.generation ? liveFrame.generation : null,
      t: Math.min(pose.sim_time, liveFrame.t),
    } : liveFrame;
    const current = getDebug(replay?.playback, displayed);
    if (debugEpoch !== undefined && debugEpoch !== current.epoch) {
      if (!current.privateAccess) panel.clearPrivate();
      release();
      clearSurface();
    }
    debugEpoch = current.epoch;
    const input = frozen?.input || replay || live;
    const snapshot = input?.snapshot;
    const debug = !frozen ? current : frozen.debug.epoch === current.epoch && frozen.debug.robotId === current.robotId
      ? frozen.debug : {
        robotId: current.robotId, privateAccess: current.privateAccess,
        debugStatus: current.debugStatus && "定格时未采集此球员的图层",
      };
    const needsFlat = frozen && (!frozen.scene || frozen.scene !== primary || !primary.inspectionPose);
    const showFlat = Boolean(snapshot && (needsFlat || !primary?.tactical2d && (preferFlat || !primary?.setTacticalSurface)));
    const next = showFlat ? (flat ||= makeFlat(canvas)) : primary;
    if (renderer !== next) clearSurface();
    renderer = next;
    canvas.hidden = !showFlat;
    field.classList.toggle("tactical-flat", showFlat);
    // Let the panel look up the new seat's choices even when it is closed.
    surface = (!shell.hidden || panel.active || renderedSeat !== debug.robotId) ? panel.render({
      snapshot, context: input?.context, plugin: getPlugin(), poses: input?.playback?.recording,
      robotId: debug.robotId, telemetry: debug.row?.telemetry, telemetryTime: debug.row?.sim_time,
      privateAccess: debug.privateAccess, observation: debug.observation, vision: debug.vision,
      debugStatus: debug.debugStatus, point: marker ? [marker.x, marker.y] : null,
      paused: Boolean(input?.paused), frozen: Boolean(frozen),
    }) : null;
    if (snapshot) renderedSeat = debug.robotId;
    onDebugDemand(current.privateAccess && (!shell.hidden || panel.debugActive));
    const point = surface?.marker && {x: surface.marker[0], y: surface.marker[1]};
    if (showFlat) flat.update(input.map);
    renderer?.setTacticalSurface?.(surface, {opacity: 1, point, immediate: true});
    const picking = Boolean(inspecting && surface);
    field.classList.toggle("tactical-picking", picking);
    shell.classList.toggle("is-inspecting", inspecting);
    dimension.disabled = !primary?.setTacticalSurface || primary.tactical2d || Boolean(needsFlat);
    dimension.textContent = showFlat && !dimension.disabled ? "3D" : "2D";
    dimension.title = showFlat && !dimension.disabled ? "切回三维球场" : "切换到二维球场";
    dimension.setAttribute("aria-pressed", String(showFlat || Boolean(primary?.tactical2d)));
    inspect.disabled = !snapshot || (!panel.active && !inspecting);
    inspect.setAttribute("aria-pressed", String(inspecting));
    inspect.textContent = inspecting ? "退出查分" : input?.paused ? "查分" : replay ? "暂停查分" : "定格查分";
    clear.hidden = !marker;
    const origin = frozen ? "定格 · 比赛继续" : replay ? "回放" : live?.label || "直播";
    const status = [origin, !frozen && input?.paused ? "已暂停" : "",
      !snapshot ? "等待场上数据" : picking && !marker ? "点选场内位置" : ""];
    const text = status.filter(Boolean).join(" · ");
    if (label.textContent !== text) label.textContent = text;
    toggle.toggleAttribute("data-active", panel.active);
  }
  function open(value) {
    shell.hidden = !value;
    toggle.setAttribute("aria-expanded", String(value));
    if (!value) {
      release();
      if (!panel.active) panel.suspend();
    }
    paint();
  }
  toggle.addEventListener("click", () => open(shell.hidden));
  $("layers-close").addEventListener("click", () => { open(false); toggle.focus(); });
  shell.addEventListener("keydown", event => {
    if (!event.defaultPrevented && event.key === "Escape") {
      event.stopPropagation();
      open(false);
      toggle.focus();
    }
  });
  dimension.addEventListener("click", () => {
    preferFlat = !preferFlat;
    paint();
  });
  inspect.addEventListener("click", () => {
    if (inspecting) release();
    else if (replay) {
      if (!replay.paused) pauseReplay();
      inspecting = true;
    } else if (live) {
      if (!live.paused) freeze();
      inspecting = true;
    }
    paint();
  });
  clear.addEventListener("click", () => {
    marker = null;
    paint();
    inspect.focus();
  });
  field.addEventListener("pointerdown", event => {
    if (event.isPrimary && event.button === 0) down = [event.clientX, event.clientY];
  }, true);
  field.addEventListener("pointercancel", () => { down = null; }, true);
  field.addEventListener("pointerup", event => {
    if (!event.isPrimary || event.button !== 0 || !down) return;
    const moved = Math.hypot(event.clientX - down[0], event.clientY - down[1]);
    down = null;
    if (!inspecting || !surface || moved > 6) return;
    const point = renderer?.pickTacticalPoint?.(event.clientX, event.clientY);
    const { length, width } = (frozen?.input || replay || live).snapshot.field;
    if (!point || Math.abs(point.x) > length / 2 || Math.abs(point.y) > width / 2) return;
    event.stopImmediatePropagation();
    marker = point;
    paint();
  }, true);
  function suspend() {
    onDebugDemand(false);
    panel.suspend();
    clearSurface();
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) suspend();
    else paint();
  });
  window.addEventListener("pagehide", suspend);
  window.addEventListener("pageshow", paint);

  return {
    get flat() { return !canvas.hidden; },
    refresh: paint,
    updateLive(input) {
      if (input) {
        toggle.hidden = false;
        panel.update(input.snapshot, input.map);
      }
      if (!replay && (live?.context !== input?.context || (live?.paused && !input?.paused && !frozen))) release();
      live = input;
      paint();
    },
    updateReplay(input, seek = false) {
      if (replay?.context !== input?.context || (replay?.paused && input?.paused === false)) release();
      else if (seek) marker = null;
      replay = input;
      paint();
    },
    reset() {
      live = replay = null;
      preferFlat = false;
      debugEpoch = renderedSeat = undefined;
      panel.reset();
      toggle.hidden = true;
      open(false);
      onDebugDemand(false);
      clearSurface();
      canvas.hidden = true;
      field.classList.remove("tactical-flat", "tactical-picking");
    },
  };
}
