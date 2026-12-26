import { debugTelemetryEntries, validFieldLayer } from "../layers/field-layers.js";
import { recordedVision } from "../layers/facts.js";
import { hasGeometricObservation, hasSight } from "./analysis-field.js";

const isRecord = value => value !== null && typeof value === "object" && !Array.isArray(value);

function validJson(value, depth = 0) {
  if (depth > 8) return false;
  if (value === null || typeof value === "boolean" || typeof value === "string" || Number.isFinite(value)) return true;
  if (Array.isArray(value)) return value.length <= 1024 && value.every(item => validJson(item, depth + 1));
  if (!isRecord(value)) return false;
  const values = Object.values(value);
  return values.length <= 64 && values.every(item => validJson(item, depth + 1));
}

function validEntry(type, value) {
  switch (type) {
    case "scalar": return Number.isFinite(value);
    case "text": return typeof value === "string";
    case "vector": return Array.isArray(value) && [2, 3].includes(value.length) && value.every(Number.isFinite);
    case "json": return validJson(value);
    default: return validFieldLayer(type, value);
  }
}

export function telemetryEntries(telemetry) {
  return debugTelemetryEntries(telemetry, validEntry);
}

// Old archives may carry raw payloads outside the debug protocol. List them
// separately from named channels; never interpret their application fields.
export function archivedEntries(player, activeGait) {
  const entries = [];
  for (const [key, value] of [
    ["控制程序", player.pilot], ["技能字段", player.skill],
    ["指令样本", activeGait === undefined ? player.gait : activeGait],
    ["决策样本", player.decision], ["本机观测", player.observation],
  ]) {
    if (value != null) entries.push({key, type: "json", value});
  }
  return entries;
}

export function recordedLayerSample(frame, player, source) {
  const value = player?.[source], observation = source === "observation";
  const t = observation ? value?.sim_time : player?.telemetry_sim_time;
  const now = frame?.sim_time_s ?? frame?.t;
  if (!isRecord(value) || !Number.isFinite(t) || !Number.isFinite(now) || t > now + 1e-6 ||
      (observation && value.generation !== frame.generation)) return null;
  return {value, t};
}

export function replayFeatures(frames) {
  const privateData = new Set(), geometricSeats = new Set();
  const visionSeats = new Set(), observation = new Set(), telemetry = new Set();
  let sight = false;
  for (const frame of frames) {
    for (const [robotId, player] of Object.entries(frame.players)) {
      sight ||= hasSight(player);
      if (hasGeometricObservation(player)) geometricSeats.add(robotId);
      if (!visionSeats.has(robotId) && recordedVision(frame, player)) visionSeats.add(robotId);
      if (!observation.has(robotId) && recordedLayerSample(frame, player, "observation")) observation.add(robotId);
      if (!telemetry.has(robotId) || !privateData.has(robotId)) {
        const entries = telemetryEntries(player.telemetry);
        if (entries.length && recordedLayerSample(frame, player, "telemetry")) telemetry.add(robotId);
        if (entries.length || archivedEntries(player).length) privateData.add(robotId);
      }
    }
    for (const tick of Array.isArray(frame.gait_updates) ? frame.gait_updates : []) {
      if (isRecord(tick)) for (const [robotId, entry] of Object.entries(tick)) if (entry != null) privateData.add(robotId);
    }
  }
  return {sight, privateData, geometricSeats, visionSeats, layerInputs: {observation, telemetry}};
}

const formatNumber = value => String(Number(value.toPrecision(6)));
const formatPoint = value => `(${value.map(formatNumber).join(", ")})`;
const types = {scalar: "数值", text: "文本", vector: "向量", arrow: "箭头", trajectory: "轨迹",
  heatmap: "热图", vector_field: "向量场", marker: "标记", json: "JSON"};

const summaries = {
  scalar: String,
  text: value => value,
  vector: formatPoint,
  arrow: value => value.map(formatPoint).join(" → ") + " m",
  trajectory: value => `${value.length} 点 · ${formatPoint(value[0])} → ${formatPoint(value.at(-1))} m`,
  heatmap: value => `${value.width} × ${value.height}`,
  vector_field: value => `${value.width} × ${value.height}`,
  marker: value => `${formatPoint(value.point)} m${value.label ? ` · ${value.label}` : ""}`,
  json: value => JSON.stringify(value, null, 2),
};

export function telemetryPanel(panel, details, list, empty, changed) {
  const rows = new Map(), doc = panel.ownerDocument;
  let activeRobotId, lastPlayer, lastGait;
  details.addEventListener("toggle", changed);

  function addRow({key, type}) {
    const row = doc.createElement("div"), header = doc.createElement("dt");
    const name = doc.createElement("span"), kind = doc.createElement("small"), value = doc.createElement("dd");
    name.textContent = key;
    kind.textContent = types[type];
    header.className = "debug-key";
    name.append(" ", kind);
    header.append(name);
    row.append(header, value);
    let preview, raw;
    if (type === "json") {
      const disclosure = doc.createElement("details");
      preview = doc.createElement("summary");
      raw = doc.createElement("div");
      disclosure.append(preview, raw);
      value.append(disclosure);
    }
    rows.set(key, {row, value, type, preview, raw});
    return rows.get(key);
  }

  return {
    reset() {
      rows.clear();
      list.replaceChildren();
      activeRobotId = lastPlayer = lastGait = undefined;
    },
    show(robotId, available, player, gait) {
      panel.hidden = !available;
      if (!available) {
        if (rows.size) this.reset();
        return;
      }
      if (!details.open && activeRobotId !== robotId) this.reset();
      if (!details.open) return;
      if (activeRobotId !== robotId || lastPlayer !== player || lastGait !== gait) {
        activeRobotId = robotId;
        lastPlayer = player;
        lastGait = gait;
        const entries = [...archivedEntries(player, gait), ...telemetryEntries(player.telemetry)];
        const keys = new Set(entries.map(entry => entry.key));
        for (const [key, {row}] of rows) {
          if (!keys.has(key)) {
            row.remove();
            rows.delete(key);
          }
        }
        empty.hidden = entries.length > 0;
        for (const [i, entry] of entries.entries()) {
          let item = rows.get(entry.key);
          if (item && item.type !== entry.type) {
            item.row.remove();
            item = null;
          }
          item ??= addRow(entry);
          const summary = summaries[entry.type](entry.value);
          const target = item.raw ?? item.value;
          if (target.textContent !== summary) {
            target.textContent = summary;
            if (item.preview) {
              const fields = isRecord(entry.value) ? Object.entries(entry.value)
                .filter(([, v]) => v !== null && typeof v !== "object")
                .slice(0, 3).map(([k, v]) => `${k}: ${v}`) : [];
              item.preview.textContent = (fields.join(" · ") || "查看数据").slice(0, 120);
            }
          }
          if (list.children[i] !== item.row) list.insertBefore(item.row, list.children[i] ?? null);
        }
      }
    },
  };
}
