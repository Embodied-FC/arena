const key = "touchline.preferences.v2";
const defaults = {
  quality: "auto", resolutionScale: 100, finish: "silver", shadows: true, standFocus: true, fps: 60, metrics: false,
  distance: 8.2, angle: 36, smoothing: 85,
  watchCamera: "auto", refereeCamera: "broadcast",
  numbers: true,
  volume: 35, reduced: matchMedia("(prefers-reduced-motion: reduce)").matches,
};
const pages = [
  ["monitor", "图形", [
    ["quality", "画质预设", { auto: "动态", lite: "流畅", balanced: "均衡", high: "高清" }],
    ["resolutionScale", "分辨率比例", [50, 120, 5, "%"]],
    ["finish", "球员外观", { silver: "默认", pearl: "备选" }],
    ["fps", "帧率上限", { 30: "30", 60: "60", 120: "120" }],
    ["shadows", "实时阴影"], ["standFocus", "看台景深"], ["metrics", "性能监视器"],
  ]],
  ["video", "镜头", [
    ["distance", "跟随距离", [4, 17, .1, " m"]], ["angle", "跟随俯角", [22, 72, 1, "°"]],
    ["smoothing", "镜头缓动", [0, 300, 5, " ms"]],
  ]],
  ["gauge", "显示", [["numbers", "球员号码"], ["reduced", "减少动效"]]],
  ["volume-2", "声音", [["volume", "比赛音量", [0, 100, 1, "%"]]]],
];
const spectatorCameras = { auto: true, broadcast: true, ball: true, free: true, top: true };
const storedFields = [
  ...pages.flatMap(([, , entries]) => entries.map(([name, , spec]) => [name, spec])),
  ["watchCamera", spectatorCameras], ["refereeCamera", spectatorCameras],
];
export const preferences = { ...defaults };
function persist() {
  try { localStorage.setItem(key, JSON.stringify(preferences)); } catch { /* Per-tab preferences. */ }
}
function read() {
  let saved, migrate;
  try {
    const current = localStorage.getItem(key);
    migrate = current === null;
    saved = JSON.parse(current ?? localStorage.getItem("touchline.preferences.v1"));
  } catch { return; }
  if (!saved) return;
  // v1 persisted the old default finish even when only the camera changed.
  for (const [name, spec] of storedFields) {
    const value = migrate && name === "finish" ? defaults.finish : saved[name];
    if (typeof value !== typeof defaults[name]) continue;
    if (Array.isArray(spec) ? value < spec[0] || value > spec[1] : spec && !Object.hasOwn(spec, value)) continue;
    preferences[name] = value;
  }
  if (migrate) persist();
}
read();

export function settingsCenter(onChange) {
  const panel = document.createElement("dialog");
  panel.id = "settings";
  panel.setAttribute("aria-labelledby", "settings-name");
  panel.innerHTML = `
    <header><h2 id="settings-name">比赛设置</h2>
    <button class="icon-button" title="关闭" aria-label="关闭"><img src="/icons/x.svg" alt=""></button></header>
    <div class="setting-pages"><div class="setting-nav"></div><div class="setting-list"></div></div>
    <div class="setting-end"><button type="button"><img src="/icons/rotate-ccw.svg" alt="">恢复默认</button>
    <button class="done">完成</button></div>`;
  document.body.append(panel);
  const metrics = document.createElement("output");
  metrics.id = "performance";
  document.querySelector(".pitch")?.append(metrics);
  const fields = new Map();
  const sections = [];
  const needs3D = new Set(["quality", "finish", "fps", "metrics", "shadows", "standFocus",
    "distance", "angle", "smoothing", "resolutionScale", "numbers"]);
  let has3D, hasAlternateFinish, opened = false;
  function sync() {
    metrics.hidden = !has3D || !preferences.metrics;
    document.documentElement.classList.toggle("reduced", preferences.reduced);
    for (const [name, update] of fields) update(preferences[name]);
    onChange();
  }
  function save() {
    persist();
    sync();
  }
  function activate(current) {
    for (const { tab, section } of sections) {
      tab.setAttribute("aria-pressed", String(tab === current));
      section.hidden = tab !== current;
    }
  }
  function setRenderer(use3D, canChangeFinish = false) {
    if (use3D === has3D && canChangeFinish === hasAlternateFinish) return;
    has3D = use3D;
    hasAlternateFinish = canChangeFinish;
    for (const { tab, section } of sections) {
      for (const row of section.children) {
        const name = row.dataset.name;
        row.hidden = (!use3D && needs3D.has(name)) || (name === "finish" && !canChangeFinish);
      }
      tab.hidden = !section.querySelector(".setting-row:not([hidden])");
    }
    if (!opened || !sections.some(({ tab, section }) => !tab.hidden && !section.hidden))
      activate(sections.find(({ tab }) => !tab.hidden).tab);
    metrics.hidden = !use3D || !preferences.metrics;
  }
  for (const [icon, title, entries] of pages) {
    const tab = document.createElement("button");
    tab.innerHTML = `<img src="/icons/${icon}.svg" alt="">${title}`;
    tab.onclick = () => activate(tab);
    panel.querySelector(".setting-nav").append(tab);
    const section = document.createElement("section");
    panel.querySelector(".setting-list").append(section);
    sections.push({ tab, section });
    for (const [name, title, spec] of entries) {
      const row = document.createElement("div");
      row.className = "setting-row";
      row.dataset.name = name;
      if (name === "resolutionScale") row.title = "相对于基础渲染尺寸缩放，受最大像素数限制";
      row.innerHTML = `<span>${title.replace("跟随", "跟球")}</span>`;
      section.append(row);
      if (spec && !Array.isArray(spec)) {
        const group = document.createElement("div");
        group.className = "setting-options";
        group.setAttribute("role", "group");
        group.setAttribute("aria-label", title);
        row.append(group);
        for (const [value, label] of Object.entries(spec)) {
          const btn = document.createElement("button");
          btn.textContent = label;
          btn.value = value;
          btn.onclick = () => {
            preferences[name] = typeof defaults[name] === "number" ? Number(value) : value;
            save();
          };
          group.append(btn);
        }
        fields.set(name, value => {
          for (const item of group.children) item.setAttribute("aria-pressed", String(item.value === String(value)));
        });
      } else {
        const input = document.createElement("input");
        input.setAttribute("aria-label", title);
        input.id = `pref-${name}`;
        input.type = spec ? "range" : "checkbox";
        row.append(input);
        const out = document.createElement("output");
        if (spec) {
          [input.min, input.max, input.step] = spec;
          row.append(out);
        }
        input.oninput = () => {
          preferences[name] = spec ? input.valueAsNumber : input.checked;
          save();
        };
        fields.set(name, value => {
          if (spec) {
            input.value = value;
            out.textContent = value + spec[3];
          } else {
            input.disabled = (name === "shadows" || name === "standFocus") && preferences.quality === "lite";
            input.checked = !input.disabled && value;
          }
        });
      }
    }
  }
  setRenderer(false);
  panel.querySelector("header button").onclick = panel.querySelector(".done").onclick = () => panel.close();
  panel.querySelector(".setting-end button").onclick = () => {
    for (const row of panel.querySelectorAll(".setting-row:not([hidden])")) {
      const name = row.dataset.name;
      preferences[name] = defaults[name];
    }
    save();
  };
  for (const button of document.querySelectorAll("[data-settings]")) {
    button.onclick = () => {
      panel.showModal();
      opened = true;
      panel.querySelector('[aria-pressed="true"]').focus();
    };
  }
  window.addEventListener("storage", e => { if (e.key === key) { read(); sync(); } });
  sync();
  return { save, setRenderer };
}
