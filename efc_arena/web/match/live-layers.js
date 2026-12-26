const EPSILON = 1e-8;
const MAX_AGE = .5;
// Recent transitions let a delayed pose pick its own samples. Older replay
// data is held only by captured poses, which the replay desk already bounds.
const MAX_TRANSITIONS = 16;

function recent(then, now) {
  return Number.isFinite(then) && Number.isFinite(now) &&
    then <= now + EPSILON && now - then <= MAX_AGE + EPSILON;
}

function seatSamples(packet, robotId, generation) {
  const row = Object.hasOwn(packet.players || {}, robotId) ? packet.players[robotId] : null;
  if (row?.generation !== generation) return {};
  const observation = row.observation;
  return {
    row: row.telemetry && recent(row.sim_time, packet.sim_time)
      ? {sim_time: row.sim_time, telemetry: row.telemetry} : null,
    camera: observation?.generation === generation && recent(observation.sim_time, packet.sim_time)
      ? {sim_time: observation.sim_time, observation, vision: row.vision} : null,
  };
}

function remember(events, sample, packetTime) {
  const previous = events.at(-1);
  // Absence takes effect when the host reported it, while a present sample
  // starts at its own timestamp and can never move behind a known change.
  const at = Math.max(previous?.at ?? -Infinity, sample?.sim_time ?? packetTime);
  if (previous && (previous.sample === null && sample === null ||
      at === previous.at && JSON.stringify(sample) === JSON.stringify(previous.sample))) return;
  if (at === previous?.at) events.pop();
  events.push({at, sample});
  if (events.length > MAX_TRANSITIONS) events.shift();
}

function transitionAt(events, time) {
  return events.findLast(event => event.at <= time + EPSILON);
}

// Keep referee samples separate from public match snapshots and pose streams.
export function makeLiveLayers({ getHeaders, onChange }) {
  let state, robotId, request, error, latestFrame, packetTime;
  let polling = false, connected = false, denied = false, epoch = 0, history = new WeakMap();
  const streams = {row: [], camera: []};

  function clearStreams() {
    for (const events of Object.values(streams)) events.length = 0;
  }

  function suspend() {
    request?.abort();
    request = error = null;
    packetTime = -Infinity;
    clearStreams();
  }

  function reset() {
    suspend();
    state = latestFrame = robotId = null;
    connected = denied = false;
    history = new WeakMap();
    epoch++;
  }

  // A paused physics frame can gain or lose private layers without a new pose.
  function annotate() {
    if (!latestFrame || !robotId || latestFrame.generation !== state?.generation) return;
    const time = latestFrame.sim_time;
    let seats = history.get(latestFrame), captured = seats?.get(robotId);
    for (const [key, events] of Object.entries(streams)) {
      const event = transitionAt(events, time);
      if (!event) continue; // A later sample or clear must not erase this frame.
      if (recent(event.sample?.sim_time, time)) (captured ||= {})[key] = event.sample;
      else if (captured) delete captured[key];
    }
    if (captured && Object.keys(captured).length) {
      if (!seats) history.set(latestFrame, seats = new Map());
      seats.set(robotId, captured);
    } else seats?.delete(robotId);
  }

  async function poll() {
    if (!polling || !connected || request || denied || !robotId) return;
    const active = request = new AbortController();
    const timeout = setTimeout(() => active.abort(), 1200);
    try {
      const response = await fetch(`/api/referee/telemetry?robot_id=${encodeURIComponent(robotId)}`, {
        headers: getHeaders(), signal: active.signal, cache: "no-store",
      });
      if (active !== request) return;
      if ([401, 403, 404].includes(response.status)) {
        reset();
        denied = true;
        onChange();
        return;
      }
      if (!response.ok) throw Error(response.status);
      const next = await response.json();
      if (active !== request) return;
      if (next.generation !== state.generation) {
        clearStreams();
        return;
      }
      if (!Number.isFinite(next.sim_time) || next.sim_time < packetTime - EPSILON) return;
      packetTime = next.sim_time;
      const samples = seatSamples(next, robotId, state.generation);
      for (const [key, events] of Object.entries(streams)) remember(events, samples[key] ?? null, packetTime);
      annotate();
      error = null;
    } catch {
      if (active !== request) return;
      clearStreams();
      error = "图层信号中断，正在重连";
    } finally {
      clearTimeout(timeout);
      if (active === request) {
        request = null;
        onChange();
      }
    }
  }

  function select(id) {
    if (id === robotId) return;
    suspend();
    robotId = id;
    void poll();
  }

  return {
    reset, select,
    setPolling(value) {
      // Do not restart a completed request from its own repaint callback.
      if (polling === value) return;
      polling = value;
      if (polling) void poll();
      else suspend();
    },
    disconnected() {
      connected = false;
      suspend();
      error = "比赛信号中断，正在重连";
    },
    update(next, id) {
      if (!next.telemetry_available) {
        if (state || denied) reset();
        return;
      }
      // GC pauses and restarts advance the generation while an independent
      // replay can still be showing an older pose. Reset only the live stream.
      // The match owner calls reset() on an actual rewind or match change.
      if (state && state.generation !== next.generation) suspend();
      state = next;
      connected = true;
      select(id);
      void poll();
    },
    capture(frame) {
      latestFrame = frame;
      annotate();
    },
    read(replay, frame) {
      if (!state || denied) return {epoch, privateAccess: false};
      const generation = replay ? replay.frame.generation : frame ? frame.generation : state.generation;
      const time = replay ? replay.cursor : frame?.t ?? state.sim_time_s;
      const source = replay?.recording?.findLast(item =>
        item.generation === generation && item.sim_time <= time + EPSILON);
      const captured = replay ? history.get(source)?.get(robotId) : null;
      function read(key) {
        if (!replay && generation !== state.generation) return null;
        const sample = replay ? captured?.[key] : transitionAt(streams[key], time)?.sample;
        return recent(sample?.sim_time, time) ? sample : null;
      }
      const row = read("row"), camera = read("camera");
      const debugStatus = !robotId ? "先选择一位球员" : replay ? "此帧没有调试图层"
        : error || "等待球员发布图层";
      return {epoch, robotId, row, observation: camera?.observation, vision: camera?.vision, privateAccess: true, debugStatus};
    },
  };
}
