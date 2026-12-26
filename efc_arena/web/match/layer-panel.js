import {fieldLayerEntries, paintFieldLayers} from '../layers/field-layers.js';
import {createFacts} from '../layers/facts.js';
import {createLayerClient} from '../layers/client.js';
import {attackDirection} from '../layers/field.js';
import {recordedLayerSample} from './analysis-telemetry.js';

const kinds = {heatmap: '热图', vector_field: '向量场', trajectory: '轨迹', marker: '标记', arrow: '箭头'};
const sources = {match: '全场', observation: '本席观测', telemetry: '本席遥测'};
const channel = layer => layer?.input ?? 'match';
const fmt = n => Number.isFinite(n) ? Number(n.toFixed(3)).toString() : '—';
const element = (tag, text, cls) => {
  const el = document.createElement(tag);
  if (text) el.textContent = text;
  if (cls) el.className = cls;
  return el;
};
function text(el, value) {
  if (el.textContent !== value) el.textContent = value;
}

// An offline recording can come from outside the match host. Treat labels as
// text, links as asset IDs only, and never evaluate model code in this page.
function readable(plugin) {
  const m = plugin?.manifest;
  const key = s => typeof s === 'string' && /^[a-z][a-z0-9_]{0,47}$/.test(s);
  return m?.schema_version === 1 && typeof m.id === 'string' && /^[a-z0-9][a-z0-9-]{0,63}$/.test(m.id) &&
    typeof m.name === 'string' && typeof m.version === 'string' && typeof plugin.source === 'string' &&
    plugin.source.length <= 131072 && typeof m.model_sha256 === 'string' && /^[0-9a-f]{64}$/.test(m.model_sha256) &&
    Array.isArray(m.layers) && m.layers.length > 0 && m.layers.length <= 32 &&
    new Set(m.layers.map(l => l?.id)).size === m.layers.length &&
    m.layers.every(l => key(l?.id) && typeof l.label === 'string' && typeof l.explanation === 'string' &&
      Object.hasOwn(sources, channel(l)) && (l.output === 'draw' ||
        ((l.output ?? 'heatmap') === 'heatmap' && typeof l.unit === 'string' &&
          Number.isFinite(l.min) && Number.isFinite(l.max) && l.max > l.min &&
          ['signed', 'log', 'sqrt', 'linear'].includes(l.palette)))) &&
    m.parameters && Object.keys(m.parameters).length <= 32 &&
    Object.entries(m.parameters).every(([id, p]) => key(id) && typeof p?.label === 'string' &&
      [p.min, p.max, p.default].every(Number.isFinite) && p.min <= p.default && p.default <= p.max) &&
    Object.values(plugin.profiles ?? {}).every(p => typeof p?.name === 'string');
}

function modelControls(container, plugin, change) {
  const {manifest, profiles = {}} = plugin;
  const initial = {}, parameters = {}, inputs = {};
  const controls = element('details'), model = element('details');
  const reset = element('button', '恢复比赛参数');
  reset.type = 'button';
  controls.append(element('summary', '调整参数'));
  for (const [name, spec] of Object.entries(manifest.parameters)) {
    const value = plugin.parameters?.[name];
    initial[name] = parameters[name] = Number.isFinite(value) && value >= spec.min && value <= spec.max ? value : spec.default;
    const label = element('label', spec.label), input = inputs[name] = element('input');
    Object.assign(input, {type: 'number', min: spec.min, max: spec.max, step: 'any', value: initial[name]});
    input.onchange = () => {
      if (!input.reportValidity() || !Number.isFinite(input.valueAsNumber)) {
        input.value = parameters[name];
        return;
      }
      parameters[name] = input.valueAsNumber;
      change();
    };
    label.append(input);
    controls.append(label);
  }
  reset.onclick = () => {
    for (const [name, value] of Object.entries(initial)) inputs[name].value = parameters[name] = value;
    change();
  };
  controls.hidden = !Object.keys(parameters).length;
  controls.append(reset, element('small', '仅预览本页。要保存配置，请在 Studio 编辑比赛。'));
  const link = element('a', '在 Studio 中打开');
  link.href = `vscode://zgdllt.brain-studio/workshop/analysis/${manifest.id}/${manifest.model_sha256}`;
  link.title = '在当前工作区打开与本场模型摘要一致的源码';
  const seats = element('div');
  model.append(element('summary', '查看模型'), element('small', `${manifest.id} · ${manifest.version} · ${manifest.model_sha256.slice(0,12)}`),
    seats, link, element('pre', plugin.source));
  container.append(controls, model);
  return {parameters, seats, profiles};
}

function choice(name, key, checked, change, kind = '') {
  const label = element('label'), input = element('input');
  Object.assign(input, {type: 'checkbox', value: key, checked});
  input.onchange = () => change(input.checked);
  label.append(input, element('span', name), element('small', kind));
  return label;
}

// Telemetry uses cell values (row 0 = -Y), not the plugin's interpolated surface.
export function cellAt({width, height, values}, field, [x, y]) {
  const u = x / field.length + .5, v = y / field.width + .5;
  if (!(u >= 0 && u <= 1 && v >= 0 && v <= 1)) return null;
  return values[Math.min(height - 1, Math.floor(v * height)) * width + Math.min(width - 1, Math.floor(u * width))];
}

// Both 2D and 3D consume this single canvas. Compose the model first so
// trajectory lines and selected targets remain legible above the raster.
function compose(canvas, field, surface, entries, opacity) {
  const {length, width} = field;
  const scale = Math.min(80, 1536 / Math.max(length, width));
  const w = Math.max(1, Math.round(length * scale)), h = Math.max(1, Math.round(width * scale));
  if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
  const ctx = canvas.getContext('2d');
  ctx.resetTransform();
  ctx.clearRect(0, 0, w, h);
  ctx.globalAlpha = opacity;
  if (surface?.canvas) ctx.drawImage(surface.canvas, 0, 0, w, h);
  ctx.setTransform(w / length, 0, 0, -h / width, w / 2, h / 2);
  paintFieldLayers(ctx, field, entries);
}

export function mountLayerPanel(root, repaint) {
  root.classList.add('pitch-layers');
  root.innerHTML = `
    <div class="pl-row"><strong>球场图层</strong><small data-time></small><button type="button" data-clear>清空</button></div>
    <div class="pl-block" data-facts></div>
    <div class="pl-block" data-analysis hidden>
      <div class="pl-row"><b data-project></b><select aria-label="假设进攻方" data-team><option value="1">蓝攻</option><option value="2">红攻</option></select></div>
      <div data-model-list class="pl-grid"></div>
      <div data-info hidden>
        <div class="pl-row"><span data-low></span><i></i><span data-high></span><select aria-label="色阶" data-scale><option value="fixed">固定色阶</option><option value="auto">自动色阶</option></select></div>
        <small data-explain></small><small data-profile></small>
      </div>
      <div data-controls></div>
    </div>
    <div class="pl-block" data-private hidden><b data-seat></b><div data-debug></div><small data-message></small></div>
    <label class="pl-opacity">透明度<input type="range" min="5" max="100" value="75"><span>75%</span></label>
    <div class="pl-values" data-readings></div>`;
  const get = key => root.querySelector(`[data-${key}]`);
  const side = get('team'), scale = get('scale'), opacity = root.querySelector('[type=range]');
  const facts = createFacts(), client = createLayerClient(() => repaint());
  const canvas = element('canvas'), selections = new Map(), enabled = new Set();
  let asset, controls, mode, seat, lastMenu, lastFacts, stamp, revision = 0;
  const selectedLayer = () => controls && asset.manifest.layers.find(layer => layer.id === mode);
  function selectMode(id) {
    mode = id;
    for (const el of get('model-list').querySelectorAll('input')) el.checked = el.value === mode;
    if (!id) client.clear();
  }
  function setAsset(plugin) {
    if (asset === plugin) return;
    if (asset) selectMode(null);
    asset = plugin;
    controls = null;
    get('model-list').replaceChildren();
    get('controls').replaceChildren();
    if (!readable(plugin)) return;
    text(get('project'), plugin.manifest.name);
    for (const layer of plugin.manifest.layers) {
      get('model-list').append(choice(layer.label, layer.id, mode === layer.id, checked => {
        selectMode(checked ? layer.id : null);
        repaint();
      }, channel(layer) === 'match' ? '' : sources[channel(layer)]));
    }
    controls = modelControls(get('controls'), asset, repaint);
  }
  function clearPrivate() {
    if (channel(selectedLayer()) !== 'match') selectMode(null);
    enabled.delete('sight');
    selections.clear();
    stamp = lastFacts = lastMenu = seat = null;
    get('debug').replaceChildren();
    get('private').hidden = true;
    text(get('message'), '');
  }
  function clear() {
    enabled.clear();
    clearPrivate();
    selectMode(null);
    lastFacts = stamp = null;
  }
  get('clear').onclick = () => { clear(); repaint(); };
  side.onchange = scale.onchange = () => repaint();
  opacity.oninput = () => { text(opacity.nextElementSibling, `${opacity.value}%`); repaint(); };

  function debugLayers({robotId, telemetry, telemetryTime, debugStatus, privateAccess, recording, index, player}) {
    seat = robotId;
    // Older recordings have untimed field drawings. When a sample has a clock,
    // honor it even in the raw draw menu.
    const available = recording ? telemetryTime == null ||
      recordedLayerSample(recording.frames[index], player, 'telemetry') : privateAccess;
    const entries = available ? fieldLayerEntries(telemetry) : [];
    const status = privateAccess && debugStatus;
    get('private').hidden = !entries.length && !status;
    const chosen = selections.get(seat) ?? new Set();
    const menu = JSON.stringify([seat, entries.map(({key, type}) => [key, type])]);
    if (lastMenu !== menu) {
      lastMenu = menu;
      text(get('seat'), `${seat || '选择球员'} · 私有调试`);
      get('debug').replaceChildren(...entries.map(({key, type}) => choice(key, key, chosen.has(key), checked => {
        if (checked) chosen.add(key); else chosen.delete(key);
        selections.set(robotId, chosen);
        repaint();
      }, kinds[type])));
    }
    text(get('message'), entries.length && Number.isFinite(telemetryTime) ? `采样 ${telemetryTime.toFixed(2)} s` : status || '');
    return entries.filter(e => chosen.has(e.key));
  }
  function matchLayers(input, messages) {
    const {snapshot, robotId, local, privateAccess, recording, features} = input;
    const sightSeats = features?.visionSeats;
    const sight = recording ? robotId ? sightSeats?.has(robotId) : !local && sightSeats?.size : privateAccess;
    const groups = facts.entries(snapshot, input).filter(g => g.id !== 'sight' || sight);
    get('facts').hidden = !groups.length;
    const menu = JSON.stringify([robotId, groups.map(g => g.id)]);
    if (lastFacts !== menu) {
      lastFacts = menu;
      const grid = element('div', '', 'pl-grid');
      for (const group of groups) grid.append(choice(group.label, group.id, enabled.has(group.id), checked => {
        if (checked) enabled.add(group.id); else enabled.delete(group.id);
        repaint();
      }));
      get('facts').replaceChildren(element('b', local ? `本席数据 · ${robotId}` :
        robotId ? `比赛数据 · ${robotId}` : '比赛数据'), grid);
    }
    return groups.filter(g => enabled.has(g.id)).flatMap(group => {
      if (group.reason) messages.push(group.reason);
      return group.entries.map(entry => ({...entry, key: group.label}));
    });
  }
  function analysisLayer(input, messages) {
    const {snapshot, context, local, point, paused, frozen, robotId, player, recording, index, features, privateAccess} = input;
    function allowed(layer) {
      const source = channel(layer);
      if (source === 'match') return !local;
      return recording ? features?.layerInputs?.[source]?.has(robotId) : privateAccess;
    }
    const layers = controls ? asset.manifest.layers : [];
    const labels = get('model-list').children;
    for (const [i, layer] of layers.entries()) labels[i].hidden = !allowed(layer);
    get('analysis').hidden = !layers.some(allowed);
    const layer = selectedLayer();
    if (layer && !allowed(layer)) selectMode(null);
    get('info').hidden = !mode;
    const source = channel(layer), scoped = source !== 'match';
    side.hidden = !layer?.side || scoped;
    if (controls) controls.seats.hidden = !mode || scoped || local;
    if (!layer || !mode) {
      client.clear();
      return null;
    }
    const draw = layer.output === 'draw';
    scale.parentElement.hidden = draw;
    text(get('explain'), layer.explanation);
    let sample;
    if (scoped) {
      text(get('profile'), `${sources[source]} · ${robotId || '未选择球员'}`);
      const archived = recording && recordedLayerSample(recording.frames[index], player, source);
      const value = recording ? archived?.value : input[source];
      const t = recording ? archived?.t : source === 'observation' ? value?.sim_time : input.telemetryTime;
      const {generation} = snapshot.frame;
      const now = recording?.frames[index]?.sim_time_s ?? snapshot.frame.t;
      if (!robotId || !value || !Number.isFinite(t) || t > now + 1e-6 ||
          (source === 'observation' && value.generation !== generation)) {
        client.clear();
        messages.push(!robotId ? '先选择一位球员' : `此帧没有${sources[source]}`);
        return null;
      }
      sample = {robot_id: robotId, team: snapshot.teams[robotId], generation, t, [source]: value};
    } else {
      describeMatch(snapshot);
    }
    const key = JSON.stringify(sample ?? [snapshot.half, snapshot.blue_defends, snapshot.frame, snapshot.previous]);
    let result = client.render(snapshot, Number(side.value), layer.id,
      {context, key, plugin: asset, parameters: controls.parameters, scale: scale.value, seat: sample});
    // A paused or inspected point must never borrow a result from a nearby frame.
    if ((paused || point || frozen) && result?.key !== key) result = null;
    if (!draw) {
      const [low, high] = result?.range ?? [layer.min, layer.max];
      text(get('low'), fmt(low));
      text(get('high'), `${fmt(high)} ${layer.unit}`);
      get('info').dataset.palette = layer.palette;
    }
    if (!result || result.reason) {
      messages.push(client.error?.message || result?.reason || '正在计算…');
      return null;
    }
    const reading = point && !draw ? `　${fmt(result.sample(...point))} ${layer.unit}` : '';
    messages.push(`${layer.label} · ${result.frame.t.toFixed(2)} s${reading}`);
    return result;
  }
  function describeMatch(snapshot) {
    const right = attackDirection(snapshot) === 1;
    text(side.options[0], right ? '蓝攻 →' : '← 蓝攻');
    text(side.options[1], right ? '← 红攻' : '红攻 →');
    const teams = [1, 2].flatMap(n => {
      const ids = Object.keys(snapshot.teams).filter(id => snapshot.teams[id] === n);
      if (!ids.length) return [];
      const names = new Set(ids.map(id => controls.profiles[id]?.name || '未绑定'));
      return [`${n === 1 ? '蓝' : '红'}方：${[...names].join(' / ')}`];
    });
    text(get('profile'), teams.join('　'));
    text(controls.seats, Object.keys(snapshot.teams).map(id => {
      const p = controls.profiles[id];
      return `${id} · ${p ? `${p.name}（${String(p.model_sha256).slice(0,12)}）` : '未绑定'}`;
    }).join('\n'));
  }
  function render(input) {
    const {snapshot, plugin, local, robotId} = input;
    const point = local ? null : input.point;
    if (!snapshot) { client.clear(); return null; }
    const messages = [];
    setAsset(plugin);
    if (plugin && !controls && !local) messages.push('分析资产格式无效');
    text(get('time'), `${snapshot.frame.t.toFixed(2)} s`);
    const entries = [...matchLayers(input, messages), ...debugLayers(input)];
    const result = analysisLayer({...input, point}, messages);
    for (const entry of result?.entries ?? []) entries.push({...entry, key: selectedLayer().label});
    if (point) {
      messages.unshift(`定点 (${fmt(point[0])}, ${fmt(point[1])}) m`);
      for (const {key, type, value} of entries) {
        if (type === 'heatmap') messages.push(`${key}　${fmt(cellAt(value, snapshot.field, point))}`);
      }
    }
    text(get('readings'), messages.join('\n'));
    get('clear').disabled = !mode && !enabled.size && !selections.size;
    if (!entries.length && !result) { stamp = null; return null; }
    // Do not upload a new Three texture just because the inspector moved.
    const next = JSON.stringify([robotId, snapshot.field.length, snapshot.field.width, opacity.value, result?.revision, entries]);
    if (stamp !== next) {
      compose(canvas, snapshot.field, result, entries, opacity.valueAsNumber / 100);
      stamp = next;
      revision++;
    }
    return {canvas, revision, marker: point || null};
  }
  return {
    render, selectMode, clearPrivate,
    update(snapshot, state) { facts.update(snapshot, state); },
    get active() { return !!(enabled.size || mode || this.debugActive); },
    get debugActive() {
      return !!selections.get(seat)?.size || enabled.has('sight') || channel(selectedLayer()) !== 'match';
    },
    suspend() { client.clear(); stamp = null; },
    reset() {
      clear(); facts.reset(); setAsset(null);
      side.value = '1'; scale.value = 'fixed';
      get('analysis').hidden = true;
      text(get('readings'), '');
    },
  };
}
