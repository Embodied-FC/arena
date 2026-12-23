const SVG = "http://www.w3.org/2000/svg";
const FIELD_UNITS = 100;
const clamp = (n, min, max) => Math.max(min, Math.min(max, n));
const round = (n, digits) => Number(n.toFixed(digits));
const playerKey = ({team, player}) => `${team}:${player}`;
const copy = (points) => points.map((point) => ({...point}));
const option = (value, text) => new Option(text, value);
const svgNode = (name, attrs) => {
  const el = document.createElementNS(SVG, name);
  Object.entries(attrs).forEach(([key, value]) => el.setAttribute(key, value));
  return el;
};

export function createReadyEditor(run) {
  const panel = document.getElementById("ready-editor");
  const find = (key) => panel.querySelector(`#ready-${key}`);
  const pitch = find("pitch");
  const chooser = find("preset");
  const playerChooser = find("player");
  const inputs = Object.fromEntries(["x", "y", "yaw"].map((key) => [key, find(key)]));
  const drafts = new Map();
  let snapshot;
  let connected = false;
  let preset = null;
  let selected = "";
  let drag = null;
  let dirtyDrawing = "";
  let lastOptions = "";
  let lastField = "";
  let lastInputs = "";

  const config = () => snapshot?.ready_positions;
  const legal = (op) => snapshot?.actions.find((item) => item.op === op && item.team === preset);
  const original = () => config()?.presets[preset] ?? [];
  const points = () => drafts.get(preset)?.points ?? original();
  const editable = () => connected && Boolean(config()?.editable) && Boolean(legal("set_ready_positions"));
  const currentPoint = () => points().find((point) => playerKey(point) === selected);
  const teamLabel = (team) => snapshot?.state.teams.find((item) => item.id === team)?.name ?? `队伍 ${team}`;
  const field = () => {
    const {length, width, circle_radius: circle} = config().field;
    const scale = FIELD_UNITS / length;
    return {length, width, scale, drawnWidth: width * scale, center: width * scale / 2, circle: circle * scale};
  };

  function updatePoint(changes) {
    if (!editable() || !selected) return;
    find("error").hidden = true;
    const base = JSON.stringify(original());
    const draft = drafts.get(preset) ?? {base, points: copy(original())};
    const point = draft.points.find((point) => playerKey(point) === selected);
    if (!point) return;
    Object.assign(point, changes);
    if (JSON.stringify(draft.points) === draft.base) drafts.delete(preset);
    else drafts.set(preset, draft);
    refresh();
  }

  function drawPitch() {
    const {scale, drawnWidth, center, circle} = field();
    const box = JSON.stringify([drawnWidth, circle]);
    if (box !== lastField) {
      lastField = box;
      pitch.setAttribute("viewBox", `-5 -5 110 ${drawnWidth + 10}`);
      find("lines").replaceChildren(
        svgNode("rect", {class: "ready-line", x: 0, y: 0, width: FIELD_UNITS, height: drawnWidth}),
        svgNode("line", {class: "ready-line", x1: 50, y1: 0, x2: 50, y2: drawnWidth}),
        svgNode("circle", {class: "ready-line", cx: 50, cy: center, r: Number.isFinite(circle) ? circle : 8}),
        svgNode("circle", {class: "ready-line", cx: 50, cy: center, r: 0.65}),
      );
    }
    const formation = points();
    const stamp = JSON.stringify([box, formation, selected]);
    if (stamp === dirtyDrawing) return;
    dirtyDrawing = stamp;
    const colors = {
      [snapshot.state.teams[0]?.id]: "#76baff", [snapshot.state.teams[1]?.id]: "#ff8b87",
    };
    const layers = [...formation].sort((a, b) => Number(playerKey(a) === selected) - Number(playerKey(b) === selected));
    find("points").replaceChildren(...layers.map((point) => {
      const key = playerKey(point);
      const isSelected = key === selected;
      const x = 50 + point.x * scale;
      const y = center - point.y * scale;
      const root = svgNode("g", {class: `ready-point${isSelected ? " active" : ""}`, transform: `translate(${x} ${y})`});
      root.style.setProperty("--ready-team", colors[point.team] ?? "#c9f169");
      const direction = svgNode("g", {transform: `rotate(${-point.yaw})`});
      direction.append(svgNode("polygon", {class: "ready-arrow", points: "2.4,-0.5 5.9,-0.5 5.9,-1.5 8,0 5.9,1.5 5.9,0.5 2.4,0.5"}));
      if (isSelected) direction.append(svgNode("circle", {class: "ready-handle", cx: 7.3, cy: 0, r: 3.6, "data-heading": key}));
      const dot = svgNode("circle", {class: "ready-player-dot", cx: 0, cy: 0, r: 2.75});
      const text = svgNode("text", {x: 0, y: 0});
      text.textContent = point.player;
      root.append(direction, dot, text, svgNode("circle", {class: "ready-handle", cx: 0, cy: 0, r: 3.6, "data-player": key}));
      return root;
    }));
  }

  function refresh() {
    const positions = config();
    panel.hidden = !positions;
    if (!positions) return;
    const presets = Object.keys(positions.presets).map(Number);
    const kickoff = positions.kickoff_team;
    if (!presets.includes(preset)) preset = presets.includes(kickoff) ? kickoff : presets[0];
    const canEdit = editable();
    pitch.dataset.editable = String(canEdit);
    find("kickoff").textContent = kickoff == null ? "暂无开球方" : `当前开球：${teamLabel(kickoff)}`;
    const formation = points();
    if (!currentPoint()) selected = formation.length ? playerKey(formation[0]) : "";
    const choiceData = presets.map((id) => [id, `${teamLabel(id)}开球${id === kickoff ? " · 当前" : ""}`]);
    const playerData = formation.map((point) => [playerKey(point), `${teamLabel(point.team)} ${point.player} 号`]);
    const optionsStamp = JSON.stringify([choiceData, playerData]);
    if (lastOptions !== optionsStamp) {
      lastOptions = optionsStamp;
      chooser.replaceChildren(...choiceData.map(([id, text]) => option(id, text)));
      playerChooser.replaceChildren(...playerData.map(([id, text]) => option(id, text)));
    }
    chooser.value = String(preset);
    playerChooser.value = selected;
    const point = currentPoint();
    const values = ["x", "y", "yaw"].map((key) => point?.[key] ?? "");
    const {length, width} = field();
    inputs.x.min = -length / 2;
    inputs.x.max = length / 2;
    inputs.y.min = -width / 2;
    inputs.y.max = width / 2;
    const inputStamp = JSON.stringify([preset, selected, values]);
    if (inputStamp !== lastInputs) {
      lastInputs = inputStamp;
      Object.keys(inputs).forEach((key, i) => { inputs[key].value = values[i]; });
    }
    Object.values(inputs).forEach((input) => { input.disabled = !canEdit || !point; });
    const draft = drafts.get(preset);
    const conflict = Boolean(draft && JSON.stringify(original()) !== draft.base);
    const mode = find("mode");
    mode.dataset.dirty = String(Boolean(draft));
    const description = conflict ? "官方预设已有更新。请撤销本机改动后再编辑。"
      : draft ? "有未保存改动" : canEdit ? "保存只更新预设，应用才移动球员。" : "当前比赛阶段仅可查看。";
    if (mode.textContent !== description) mode.textContent = description;
    find("save").disabled = !canEdit || !draft || conflict;
    find("discard").disabled = !draft;
    find("apply").hidden = !legal("apply_ready_positions");
    find("apply").disabled = !connected || Boolean(draft);
    drawPitch();
  }

  chooser.addEventListener("change", () => {
    find("error").hidden = true;
    preset = Number(chooser.value);
    refresh();
  });
  playerChooser.addEventListener("change", () => { selected = playerChooser.value; refresh(); });
  for (const [key, input] of Object.entries(inputs)) {
    input.addEventListener("change", () => {
      const fallback = currentPoint()?.[key];
      const parsed = input.valueAsNumber;
      const value = Number.isFinite(parsed) ? round(clamp(parsed, Number(input.min), Number(input.max)), key === "yaw" ? 1 : 3) : fallback;
      if (value != null) {
        input.value = value;
        updatePoint({[key]: value});
      }
    });
  }
  pitch.addEventListener("pointerdown", (ev) => {
    const hit = ev.target.closest("[data-player], [data-heading]");
    if (!hit || (ev.pointerType === "mouse" && ev.button !== 0)) return;
    const heading = hit.dataset.heading;
    selected = heading ?? hit.dataset.player;
    if (editable()) {
      const matrix = pitch.getScreenCTM();
      if (!matrix) return;
      const anchor = new DOMPoint(ev.clientX, ev.clientY).matrixTransform(matrix.inverse());
      const current = currentPoint();
      const {scale, center} = field();
      drag = {
        pointer: ev.pointerId, heading: Boolean(heading),
        dx: 50 + current.x * scale - anchor.x, dy: center - current.y * scale - anchor.y,
      };
      pitch.setPointerCapture(ev.pointerId);
      ev.preventDefault();
    }
    refresh();
  });
  pitch.addEventListener("pointermove", (ev) => {
    if (drag?.pointer !== ev.pointerId || !editable()) return;
    const mapped = new DOMPoint(ev.clientX, ev.clientY).matrixTransform(pitch.getScreenCTM().inverse());
    const {scale, center, length, width} = field();
    if (drag.heading) {
      const point = currentPoint();
      const dx = mapped.x - (50 + point.x * scale);
      const dy = (center - point.y * scale) - mapped.y;
      if (Math.hypot(dx, dy) >= 1) updatePoint({yaw: round(Math.atan2(dy, dx) * 180 / Math.PI, 1)});
    } else {
      updatePoint({
        x: round(clamp((mapped.x + drag.dx - 50) / scale, -length / 2, length / 2), 3),
        y: round(clamp((center - mapped.y - drag.dy) / scale, -width / 2, width / 2), 3),
      });
    }
  });
  for (const eventName of ["pointerup", "pointercancel", "lostpointercapture"]) {
    pitch.addEventListener(eventName, (event) => { if (drag?.pointer === event.pointerId) drag = null; });
  }
  find("discard").addEventListener("click", () => {
    find("error").hidden = true;
    drafts.delete(preset);
    refresh();
  });
  find("save").addEventListener("click", () => {
    const action = legal("set_ready_positions");
    if (!action || !editable() || !drafts.has(preset)) return;
    const saving = preset;
    find("error").hidden = true;
    run(action, {positions: copy(points())}, () => { drafts.delete(saving); refresh(); });
  });
  find("apply").addEventListener("click", () => {
    const action = legal("apply_ready_positions");
    if (action && connected && !drafts.has(preset)) {
      find("error").hidden = true;
      run(action);
    }
  });
  return {
    reject(action, message) {
      if (action.team === preset && ["set_ready_positions", "apply_ready_positions"].includes(action.op)) {
        find("error").textContent = message;
        find("error").hidden = false;
      }
    },
    render(response, online) {
      snapshot = response;
      connected = online;
      refresh();
    },
  };
}
