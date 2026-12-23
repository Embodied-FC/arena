const RECORDS = "efc-arena:trial-bests:v1";
const OUTCOMES = {
  goal: "进球", miss: "未进", time: "超时", gate: "过门",
  save: "扑出", conceded: "失球", wide: "未扑出",
};
const SHOOT_CONTROLS = "左键朝球门拖动，松开出脚；手柄用 RT / R2 和右摇杆瞄准。";
const description = {
  shooting: SHOOT_CONTROLS,
  custom_shooting: SHOOT_CONTROLS,
  dribbling: "按住右键拖动，或用 LT / L2 加左摇杆。跟着路线图上的亮绿色球门走。",
  goalkeeping: "路线图会预告来球。用方向键或左摇杆移到线路上，把球挡开。",
};
const SHOT_FIELDS = {
  robot_x: "机器人 X（米）", robot_y: "机器人 Y（米）", robot_heading_deg: "机器人朝向（°）",
  ball_x: "球 X（米）", ball_y: "球 Y（米）", attempts: "练习次数",
};

export function trialRecord(trial) {
  if (trial?.status !== "finished" || !Number.isInteger(trial.score) ||
      !Number.isInteger(trial.target) || trial.score < 0 || trial.score > trial.target ||
      !Number.isFinite(trial.elapsed_s) || trial.elapsed_s < 0) return null;
  return { score: trial.score, target: trial.target, elapsed_s: trial.elapsed_s };
}

export function beatsBest(next, best) {
  return Boolean(next && (!best || best.target !== next.target || next.score > best.score ||
    (next.score === next.target && best.score === next.score && next.elapsed_s < best.elapsed_s)));
}

export function shotTooClose(setup, minimum) {
  return Math.hypot(setup.robot_x - setup.ball_x, setup.robot_y - setup.ball_y) + 1e-9 < minimum;
}

function readBest(id) {
  try {
    const data = JSON.parse(localStorage.getItem(RECORDS) || "{}")[id];
    return trialRecord({ ...data, status: "finished" });
  } catch { return null; }
}

function storeBest(id, record) {
  try {
    const all = JSON.parse(localStorage.getItem(RECORDS) || "{}");
    localStorage.setItem(RECORDS, JSON.stringify({ ...all, [id]: record }));
    return true;
  } catch { return false; }
}

const seconds = n => `${Number(n || 0).toFixed(1)} 秒`;
const grade = ({ score, target }) => `${score} / ${target}`;
const svg = (tag, attrs) => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  return node;
};

function drawMap(map, state) {
  const { trial, ball, robots, field } = state;
  const player = robots?.blue_1;
  if (!player || !ball || !field) return;
  const dribble = trial.id === "dribbling", keeper = trial.id === "goalkeeping";
  const custom = Boolean(trial.setup);
  const half = field.length / 2;
  const xmin = custom ? -half - 0.5 : dribble ? -6 : keeper ? -half - 0.5 : half - 7;
  const xmax = dribble ? 4.4 : keeper ? -half + 7 : half + 0.5;
  const width = custom ? field.width / 2 + 0.5 : dribble ? 3.1 : 2.7;
  const scale = Math.min(184 / (xmax - xmin), 44 / width);
  const px = x => custom ? 100 + scale * x : 8 + 184 * (x - xmin) / (xmax - xmin);
  const py = y => 53 - (custom ? scale : 44 / width) * y;
  const clipped = (x, y) => [Math.min(196, Math.max(4, px(x))), Math.min(102, Math.max(4, py(y)))];
  const line = (className, x1, y1, x2, y2) => svg("line", {
    class: className, x1: px(x1), y1: py(y1), x2: px(x2), y2: py(y2),
  });
  const marks = [line("trial-map-axis", xmin, 0, xmax, 0)];
  if (custom) {
    const edge = field.width / 2;
    marks.push(line("trial-map-line", -half, -edge, half, -edge),
      line("trial-map-line", -half, edge, half, edge),
      line("trial-map-line", -half, -edge, -half, edge),
      line("trial-map-axis", 0, -edge, 0, edge));
    const heading = player.yaw ?? 0;
    marks.push(line("trial-map-heading", player.x, player.y,
      player.x + 1.25 * Math.cos(heading), player.y + 1.25 * Math.sin(heading)));
  }
  if (!dribble) {
    const x = keeper ? -half : half;
    const edge = custom ? field.width / 2 : width;
    marks.push(line("trial-map-line", x, -edge, x, edge),
      line("trial-map-goal", x, -field.goal_width / 2, x, field.goal_width / 2));
  }
  if (keeper && trial.goal_target) {
    const [x, y] = trial.goal_target;
    if (!trial.resetting && trial.feed_in_s > 0) marks.push(line("trial-map-feed", ball[0], ball[1], x, y));
    marks.push(svg("circle", { class: "trial-map-target", cx: px(x), cy: py(y), r: 3.5 }));
  }
  for (const [i, [x, y, w]] of (trial.gates || []).entries()) {
    const status = i === trial.score ? "next" : i < trial.score ? "done" : "future";
    const gate = line(`trial-map-gate ${status}`, x, y-w, x, y+w);
    const label = svg("text", { class: `trial-map-label ${status}`, x: px(x) + 5, y: py(y+w) + 10 });
    label.textContent = String(i+1);
    marks.push(gate, label);
  }
  const [rx, ry] = clipped(player.x, player.y);
  const [bx, by] = clipped(ball[0], ball[1]);
  marks.push(svg("circle", { class: "trial-map-player", cx: rx, cy: ry, r: 4.4 }),
    svg("circle", { class: "trial-map-ball", cx: bx, cy: by, r: 3 }));
  map.replaceChildren(...marks);
}

export function createTrials(host, { join, start, exit, fieldFocus }) {
  const chooser = document.createElement("dialog");
  chooser.className = "trial-chooser";
  chooser.setAttribute("aria-labelledby", "trial-chooser-title");
  chooser.innerHTML = `
    <div class="trial-kicker"><span>EFC ARENA</span><span>TRAINING GROUND</span></div>
    <h2 id="trial-chooser-title">训练挑战</h2>
    <div data-trial-list>
      <p class="trial-copy">选一个项目，上场练一轮。</p>
      <div class="trial-catalog"></div>
      <div class="trial-actions"><button data-close type="button">返回主菜单</button></div>
    </div>
    <form class="trial-editor" hidden>
      <p class="trial-copy">球场中心是 (0, 0)，0° 朝右，90° 朝上。向右侧球门射门；每球 14 秒，下一球回到同一布置。</p>
      <svg class="trial-map" viewBox="0 0 200 106" role="img" aria-label="开球布置：蓝点为机器人，白点为球，右侧为目标球门"></svg>
      <div class="trial-editor-fields"></div>
      <div class="trial-actions">
        <button type="submit" class="trial-primary">进入训练</button>
        <button type="button" data-back>返回训练列表</button>
      </div>
    </form>
    <p class="trial-message" role="status"></p>`;
  document.body.append(chooser);
  const listPanel = chooser.querySelector("[data-trial-list]"), editor = chooser.querySelector("form");
  const pickerTitle = chooser.querySelector("h2"), pickerMessage = chooser.querySelector(".trial-message");
  const root = document.createElement("div");
  root.className = "trial-layer";
  root.hidden = true;
  root.innerHTML = `
    <div class="trial-curtain">
      <section class="trial-card" aria-labelledby="trial-card-title">
        <div class="trial-kicker"><span>EFC ARENA / 训练</span><span data-card-tag></span></div>
        <h2 id="trial-card-title"></h2>
        <p class="trial-copy" data-objective></p>
        <p class="trial-copy" data-setup-summary hidden></p>
        <div class="trial-result" hidden><strong></strong><span></span><ol class="trial-outcomes"></ol></div>
        <div class="trial-best"><span>本地最佳</span><strong></strong></div>
        <div class="trial-actions">
          <button type="button" class="trial-primary" data-start disabled>开始挑战</button>
          <button type="button" data-exit>返回主菜单</button>
        </div>
        <p class="trial-message" role="status"></p>
      </section>
    </div>
    <section class="trial-live" aria-label="挑战进度" hidden>
      <header><strong data-live-title></strong><button type="button" data-exit>退出挑战</button></header>
      <div class="trial-progress"><span data-live-score></span><span data-trial-time></span></div>
      <p class="trial-cue"></p>
      <svg class="trial-map" viewBox="0 0 200 106" role="img" aria-label="挑战路线图：蓝点为机器人，白点为球"></svg>
    </section>`;
  host.append(root);
  const $ = selector => root.querySelector(selector);
  const intro = $(".trial-curtain"), live = $(".trial-live"), play = $("[data-start]");
  let mode, observation, snapshot, pending, polling, recorded, joining, editButton;
  let phase = "intro", index, buttons = [];
  const blocking = () => !root.hidden && (phase !== "playing" || pending === "exit");
  const available = panel => [...panel.querySelectorAll("button:not(:disabled), input:not(:disabled)")]
    .filter(node => !node.closest("[hidden]"));
  const focusDefault = () => {
    if (!document.querySelector("dialog[open]")) (play.disabled ? $("[data-exit]") : play).focus({ preventScroll: true });
  };

  function setPhase(next) {
    const changed = phase !== next;
    phase = next;
    const playing = phase === "playing";
    intro.hidden = playing;
    live.hidden = !playing;
    if (!changed) return;
    if (playing) fieldFocus?.();
    else {
      focusDefault();
      requestAnimationFrame(() => {
        if (!root.hidden && phase === next && !root.contains(document.activeElement)) focusDefault();
      });
    }
  }

  function bestLabel() {
    $(".trial-best").hidden = Boolean(mode.setup);
    if (mode.setup) return;
    const best = readBest(mode.id);
    $(".trial-best strong").textContent = best ? `${grade(best)} · ${seconds(best.elapsed_s)}` : "暂无成绩";
  }

  function setButtons() {
    play.disabled = !observation || Boolean(pending);
    for (const button of root.querySelectorAll("[data-exit]")) button.disabled = Boolean(pending);
  }

  function result(state) {
    const trial = state.trial;
    const record = trialRecord(trial);
    const improved = !mode.setup && trial.run !== recorded &&
      beatsBest(record, readBest(mode.id)) && storeBest(mode.id, record);
    recorded = trial.run;
    if (improved) $(".trial-result").dataset.record = "true";
    const outcome = $(".trial-result");
    outcome.hidden = false;
    outcome.querySelector("strong").textContent = grade(trial);
    outcome.querySelector("span").textContent = `${mode.metric} · ${seconds(trial.elapsed_s)}`;
    const items = trial.outcomes.map(label => {
      const item = document.createElement("li");
      item.textContent = OUTCOMES[label];
      item.dataset.hit = ["goal", "gate", "save"].includes(label);
      return item;
    });
    outcome.querySelector("ol").replaceChildren(...items);
    $("h2").textContent = trial.score === trial.target ? "挑战达成" : "挑战结束";
    $("[data-card-tag]").textContent = outcome.dataset.record ? "刷新本地最佳" : mode.title;
    $("[data-objective]").textContent = trial.finish_reason === "out" ? "球已出界 · " + mode.title :
      trial.finish_reason === "time" ? "用时已到 · " + mode.title : mode.title;
    play.textContent = "再练一轮";
    bestLabel();
    setPhase("finished");
  }

  function ingest(state) {
    const trial = state?.trial;
    if (!mode || trial?.id !== mode.id ||
        (snapshot && (trial.run < snapshot.trial.run || state.sim_time_s < snapshot.sim_time_s))) return;
    snapshot = state;
    if (trial.status === "finished") {
      if (phase !== "finished") result(state);
      polling?.abort();
      polling = null;
      return;
    }
    $(".trial-result").removeAttribute("data-record");
    setPhase("playing");
    $("[data-live-score]").textContent = `${mode.metric} ${grade(trial)}`;
    $("[data-trial-time]").textContent = `${Math.ceil(trial.remaining_s)} 秒`;
    const previous = OUTCOMES[trial.outcomes.at(-1)];
    $(".trial-cue").textContent = trial.resetting ? `${previous} · 准备下一球` :
      mode.id === "dribbling" ? `下一道门 · ${trial.score + 1}` :
      mode.id === "goalkeeping" && trial.feed_in_s > 0 ? `第 ${trial.attempt} 球 · 预备 ${seconds(trial.feed_in_s)}` :
      `第 ${trial.attempt} 球 · ${mode.id === "goalkeeping" ? "拦住来球" : "向对面球门射门"}`;
    drawMap($(".trial-map"), state);
  }

  function watch() {
    if (polling) return;
    const controller = polling = new AbortController();
    async function refresh() {
      if (controller.signal.aborted) return;
      try {
        const res = await fetch("/api/match/state", {
          cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(1500)]),
        });
        if (res.ok) {
          const state = await res.json();
          if (!controller.signal.aborted) ingest(state);
        }
      } catch { /* The player socket controls disconnect and input. */ }
      if (!controller.signal.aborted) setTimeout(refresh, 220);
    }
    void refresh();
  }

  play.onclick = async () => {
    if (play.disabled || !mode) return;
    const owner = mode;
    const generation = Math.max(observation.generation, snapshot?.generation || 0);
    pending = "start";
    setButtons();
    $(".trial-message").textContent = "正在布置球场…";
    try {
      const state = await start({ id: mode.id, generation, ...(mode.setup ? { setup: mode.setup } : {}) });
      if (mode !== owner) return;
      if (!state?.trial) throw Error("球场尚未就绪，请重试。");
      $(".trial-message").textContent = "";
      ingest(state);
      if (phase === "playing") watch();
    } catch (error) {
      if (mode === owner) $(".trial-message").textContent = error?.message || "挑战未能启动，请重试。";
    } finally {
      if (mode === owner) {
        pending = null;
        setButtons();
        if (blocking()) focusDefault();
      }
    }
  };

  async function leave() {
    if (!mode || pending) return;
    const owner = mode;
    pending = "exit";
    setButtons();
    try {
      await exit({ generation: snapshot ? Math.max(observation?.generation || 0, snapshot.generation) : null });
    } catch (error) {
      if (mode === owner) {
        if (phase === "playing") $(".trial-cue").textContent = "暂时无法退出，请重试。";
        else $(".trial-message").textContent = error?.message || "暂时无法退出，请重试。";
      }
    } finally {
      if (mode === owner) {
        pending = null;
        setButtons();
      }
    }
  }
  for (const button of root.querySelectorAll("[data-exit]")) button.onclick = leave;
  chooser.querySelector("[data-close]").onclick = () => { if (!joining) chooser.close(); };
  const closeEditor = () => {
    editor.hidden = true;
    listPanel.hidden = false;
    pickerTitle.textContent = "训练挑战";
    pickerMessage.textContent = "";
    editButton?.focus({ preventScroll: true });
  };
  chooser.querySelector("[data-back]").onclick = closeEditor;
  chooser.addEventListener("cancel", event => {
    if (!joining && editor.hidden) return;
    event.preventDefault();
    if (!joining) closeEditor();
  });

  async function enter(entry, anchor) {
    if (joining) return;
    joining = true;
    const actions = available(chooser);
    for (const node of actions) node.disabled = true;
    pickerMessage.textContent = "正在进入球场…";
    try {
      await join(entry);
      chooser.close();
      if (mode) focusDefault();
    } catch (error) {
      pickerMessage.textContent = error?.message || "现在无法进入训练，请重试。";
    } finally {
      joining = false;
      for (const node of actions) node.disabled = false;
      if (chooser.open) anchor.focus({ preventScroll: true });
    }
  }

  function edit(entry, field, button) {
    if (joining) return;
    editButton = button;
    const inputs = Object.entries(SHOT_FIELDS).map(([name, title]) => {
      const label = document.createElement("label"), input = document.createElement("input");
      input.type = "number";
      input.name = name;
      input.required = true;
      input.step = name === "attempts" ? "1" : "any";
      [input.min, input.max] = entry.limits[name];
      input.value = entry.setup[name];
      label.append(title, input);
      return label;
    });
    editor.querySelector(".trial-editor-fields").replaceChildren(...inputs);
    const read = () => Object.fromEntries(inputs.map(label => {
      const input = label.querySelector("input");
      return [input.name, input.valueAsNumber];
    }));
    const update = () => {
      const setup = read();
      const tooClose = shotTooClose(setup, entry.min_separation_m);
      editor.elements.ball_x.setCustomValidity(tooClose ?
        `机器人与球至少相距 ${entry.min_separation_m} 米。` : "");
      pickerMessage.textContent = tooClose ? editor.elements.ball_x.validationMessage : "";
      if (![setup.robot_x, setup.robot_y, setup.robot_heading_deg, setup.ball_x, setup.ball_y].every(Number.isFinite)) return;
      drawMap(editor.querySelector(".trial-map"), {
        trial: { id: entry.id, setup }, field, ball: [setup.ball_x, setup.ball_y],
        robots: { blue_1: { x: setup.robot_x, y: setup.robot_y, yaw: setup.robot_heading_deg * Math.PI / 180 } },
      });
    };
    editor.oninput = update;
    editor.onsubmit = event => {
      event.preventDefault();
      update();
      if (editor.reportValidity()) void enter({ ...entry, setup: read() }, event.submitter ?? editor.elements[0]);
    };
    listPanel.hidden = true;
    editor.hidden = false;
    pickerTitle.textContent = entry.title;
    update();
    editor.elements.robot_x.focus({ preventScroll: true });
  }

  function move(panel, step) {
    const nodes = available(panel);
    if (!nodes.length) return;
    const current = nodes.indexOf(document.activeElement);
    nodes[current < 0 ? 0 : (current + step + nodes.length) % nodes.length].focus({ preventScroll: true });
  }

  window.addEventListener("keydown", event => {
    if (!chooser.open && (root.hidden || document.querySelector("dialog[open]"))) return;
    if (!chooser.open && blocking() && event.key === "Escape" && !event.repeat) {
      event.preventDefault();
      event.stopPropagation();
      void leave();
    } else if (event.target instanceof HTMLInputElement) {
      return;
    } else if ((chooser.open || blocking()) && ["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) {
      event.preventDefault();
      event.stopPropagation();
      move(chooser.open ? chooser : intro, ["ArrowLeft", "ArrowUp"].includes(event.key) ? -1 : 1);
    }
  }, true);

  function reset() {
    polling?.abort();
    polling = mode = observation = snapshot = pending = recorded = null;
    root.hidden = true;
    host.classList.remove("playing-trial");
    phase = "intro";
  }

  return {
    open(catalog, field) {
      if (chooser.open || !Array.isArray(catalog) || !catalog.length) return;
      const list = chooser.querySelector(".trial-catalog");
      closeEditor();
      list.replaceChildren(...catalog.map((entry, i) => {
        const button = document.createElement("button");
        button.type = "button";
        const order = document.createElement("b"), title = document.createElement("strong"),
          detail = document.createElement("span"), best = document.createElement("small");
        order.textContent = `0${i + 1}`;
        title.textContent = entry.title;
        detail.textContent = entry.objective;
        const current = !entry.setup && readBest(entry.id);
        best.textContent = current ? `最佳 ${grade(current)}` : entry.label;
        button.append(order, title, detail, best);
        button.onclick = () => entry.setup ? edit(entry, field, button) : void enter(entry, button);
        return button;
      }));
      chooser.showModal();
      list.querySelector("button")?.focus();
    },
    connect(metadata) {
      reset();
      if (!metadata) return;
      mode = metadata;
      root.hidden = false;
      host.classList.add("playing-trial");
      intro.hidden = false;
      live.hidden = $(".trial-result").hidden = true;
      $(".trial-result").removeAttribute("data-record");
      $("h2").textContent = $("[data-live-title]").textContent = mode.title;
      $("[data-card-tag]").textContent = mode.label;
      $("[data-objective]").textContent = `${mode.objective} ${description[mode.id] || ""}`;
      const summary = $("[data-setup-summary]");
      const setup = mode.setup;
      summary.hidden = !setup;
      summary.textContent = setup ? `${setup.attempts} 球 · 机器人 (${setup.robot_x}, ${setup.robot_y})、朝向 ${setup.robot_heading_deg}° · 球 (${setup.ball_x}, ${setup.ball_y})` : "";
      $(".trial-message").textContent = "";
      play.textContent = setup ? "开始训练" : "开始挑战";
      bestLabel();
      setButtons();
    },
    observe(obs) {
      if (!mode) return;
      const first = !observation;
      observation = obs;
      setButtons();
      if (first && phase === "intro" && !document.querySelector("dialog[open]")) focusDefault();
      if (phase === "playing" && obs.match.phase === "finished") watch();
    },
    menu(pad) {
      const down = Array.from(pad?.buttons || [], button => Boolean(button?.pressed));
      const edge = i => index === pad?.index && down[i] && !buttons[i];
      const a = edge(0), b = edge(1), view = edge(8);
      const horizontal = edge(14) ? -1 : edge(15) ? 1 : 0;
      const vertical = edge(12) ? -1 : edge(13) ? 1 : 0;
      index = pad?.index;
      buttons = down;
      const panel = chooser.open ? chooser : blocking() ? intro : null;
      if (document.hidden || !document.hasFocus()) return Boolean(panel);
      if (!root.hidden && phase === "playing" && view && !document.querySelector("dialog[open]")) {
        void leave();
        return true;
      }
      if (!panel || (!chooser.open && document.querySelector("dialog[open]"))) return false;
      const selected = document.activeElement;
      if (chooser.open && !editor.hidden && selected instanceof HTMLInputElement && horizontal) {
        const unit = selected.name === "robot_heading_deg" ? 5 : selected.name === "attempts" ? 1 : 0.1;
        const value = selected.valueAsNumber || 0;
        selected.value = Math.max(+selected.min, Math.min(+selected.max, +(value + horizontal * unit).toFixed(2)));
        selected.dispatchEvent(new Event("input", { bubbles: true }));
      } else if (vertical || horizontal) move(panel, vertical || horizontal);
      if (a) {
        if (panel.contains(document.activeElement)) document.activeElement.click();
        else move(panel, 1);
      } else if (b) {
        if (chooser.open && !joining) (editor.hidden ? chooser.close() : closeEditor());
        else if (!chooser.open) void leave();
      }
      return true;
    },
    get blocking() { return blocking(); },
    get active() { return !root.hidden; },
    reset,
  };
}
