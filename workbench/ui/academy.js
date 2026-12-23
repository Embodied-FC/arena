const actions = {
  train: "训练", evaluate: "评测", adopt: "采用技能", tryout: "试跑", "open-studio": "打开 Studio",
};
const meters = value => Number.isFinite(value) ? `${value.toFixed(2)}\u00a0m` : "—";
const percentage = value => Number.isFinite(value) ? `${new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 }).format(value * 100)}%` : "—";
const seconds = value => Number.isFinite(value) ? `${value.toFixed(2)} 秒` : "—";
const count = value => Number.isFinite(value) ? new Intl.NumberFormat("zh-CN").format(value) : "—";
const steps = ["train", "evaluate", "adopt", "tryout"];
const fields = { train: "train", evaluate: "evaluation", adopt: "adoption", tryout: "tryout" };

function node(tag, text, className) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (className) el.className = className;
  return el;
}

function text(el, value) {
  if (el.textContent !== value) el.textContent = value;
}

export function academyActions(status, pending = null) {
  const idle = status && !status.busy && !status.active && !pending;
  const ready = idle && status.available;
  const run = status?.run;
  return {
    train: !!ready,
    evaluate: !!(ready && run?.train && !run.evaluation),
    adopt: !!(ready && run?.evaluation && !run.adoption),
    tryout: !!(ready && run?.adoption),
    "open-studio": !!(idle && status.studio?.available),
  };
}

export function evaluationRows(lab) {
  const baseline = lab?.zero_residual;
  if (!lab || !baseline) return [];
  const metrics = [
    ["成功率", "success_rate", percentage], ["跌倒率", "fall_rate", percentage],
    ["平均回合步数", "mean_episode_length", value => Number.isFinite(value) ? value.toFixed(1) : "—"],
    ["平均奖励", "mean_reward", value => Number.isFinite(value) ? value.toFixed(3) : "—"],
  ];
  return metrics.map(([label, key, fmt]) => ({ label, baseline: fmt(baseline[key]), candidate: fmt(lab[key]) }));
}

export function trajectoryLayout(points, field) {
  const samples = Array.isArray(points) ? points : [];
  // The fixed Walk Starter tryout uses the native Workbench small pitch.
  const length = field?.length_m > 0 && Number.isFinite(field.length_m) ? field.length_m : 3;
  const width = field?.width_m > 0 && Number.isFinite(field.width_m) ? field.width_m : 2.4;
  const scale = Math.min(294 / length, 196 / width);
  const fieldWidth = length * scale, fieldHeight = width * scale;
  const x = 170 - fieldWidth / 2, y = 116 - fieldHeight / 2;
  const coords = samples.filter(record => Array.isArray(record) && record.length >= 3 && record.slice(0, 3).every(Number.isFinite))
    .map(([, x, y]) => [Math.round((170 + x * scale) * 10) / 10, Math.round((116 - y * scale) * 10) / 10]);
  return { field: { x, y, width: fieldWidth, height: fieldHeight }, coords };
}

function request(action) {
  return fetch(action ? `/api/academy/${action}` : "/api/academy", action ? {
    method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
  } : { cache: "no-store" }).then(async response => {
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw Error(body.message || body.error || (response.status === 404 ?
      "当前比赛服务没有开启本机训练场。" : `训练场请求失败（${response.status}）`));
    return body;
  });
}

export function createAcademy(host, { exit }) {
  const root = node("main", null, "efc-academy");
  root.hidden = true;
  root.setAttribute("aria-labelledby", "academy-title");
  root.innerHTML = `
    <header class="ac-top">
      <span class="ac-brand"><img src="/mark.svg" width="32" height="32" alt=""> EFC ARENA</span>
      <button type="button" data-exit>← 返回主菜单</button>
    </header>
    <div class="ac-content">
      <div class="ac-hero">
        <p class="ac-eyebrow">ACADEMY / LOCAL</p>
        <h1 id="academy-title" tabindex="-1">球员训练场<span>.</span></h1>
        <p class="ac-hero-copy">从 T2 步态开始，训练一个技能，用同一组任务比较，再让球员上场试跑。</p>
        <div class="ac-hero-meta">
          <span class="ac-chip" data-connection>正在连接本机训练场…</span>
          <button type="button" data-tactics>球队战术编辑 ↓</button>
        </div>
      </div>
      <div class="ac-columns">
        <section class="ac-project" aria-labelledby="ac-project-title">
          <div class="ac-section-head"><div>
            <p class="ac-eyebrow">01 / SKILL DEVELOPMENT</p>
            <h2 id="ac-project-title">球员技能成长</h2>
          </div><span class="ac-chip" data-project-tag hidden>T2</span></div>
          <div class="ac-project-note" data-project hidden>
            <div><strong data-project-name></strong><p data-project-method></p></div>
            <span class="ac-tag">本机 CPU · PPO</span>
          </div>
          <p class="ac-status" data-status role="status" aria-live="polite"></p>
          <button class="ac-retry" type="button" data-retry hidden>重新连接</button>
          <ol class="ac-steps">
            <li data-step="train">
              <span class="ac-step-index" aria-hidden="true">01</span>
              <div class="ac-step-main"><h3>训练修正策略</h3><p data-train-hint>在已发布的 T2 步态上叠加学到的关节修正。</p></div>
              <div class="ac-step-action"><span class="ac-state" data-state></span><button class="ac-primary" type="button" data-action="train" disabled>开始训练</button></div>
              <div class="ac-step-extra" data-training hidden></div>
            </li>
            <li data-step="evaluate">
              <span class="ac-step-index" aria-hidden="true">02</span>
              <div class="ac-step-main"><h3>评测前后差别</h3><p data-eval-hint>比较原步态与训练结果，再做一次 Arena 验证。</p></div>
              <div class="ac-step-action"><span class="ac-state" data-state></span><button type="button" data-action="evaluate" disabled>评测并比较</button></div>
              <div class="ac-step-extra ac-comparison" data-comparison hidden>
                <table><caption data-comparison-caption>Lab 仿真对照</caption><thead><tr><th scope="col">指标</th><th scope="col">原步态</th><th scope="col">加上修正</th></tr></thead><tbody></tbody></table>
                <p data-comparison-note></p><p data-arena-evaluation></p>
              </div>
            </li>
            <li data-step="adopt">
              <span class="ac-step-index" aria-hidden="true">03</span>
              <div class="ac-step-main"><h3>选择球员技能</h3><p data-adopt-hint>查看评测后，再决定是否为训练项目采用技能。</p></div>
              <div class="ac-step-action"><span class="ac-state" data-state></span><button type="button" data-action="adopt" disabled>采用新技能</button></div>
              <div class="ac-step-extra ac-choice" data-choice hidden><button type="button" data-keep>保留原步态</button><span data-decision></span></div>
            </li>
            <li data-step="tryout">
              <span class="ac-step-index" aria-hidden="true">04</span>
              <div class="ac-step-main"><h3>试跑已采用的技能</h3><p data-tryout-hint>在 Arena 中运行装载新技能的球员。</p></div>
              <div class="ac-step-action"><span class="ac-state" data-state></span><button type="button" data-action="tryout" disabled>上场试跑</button></div>
              <div class="ac-step-extra ac-result" data-tryout hidden>
                <p class="ac-result-note" data-previous-tryout hidden>上一次试跑结果</p>
                <dl><div><dt>向前移动</dt><dd data-distance>—</dd></div><div><dt>运行时长</dt><dd data-seconds>—</dd></div><div><dt>触球物理步</dt><dd data-touches>—</dd></div></dl>
                <figure data-trajectory hidden>
                  <svg viewBox="0 0 340 232" role="img" aria-label="Arena 试跑的真实球员移动轨迹">
                    <rect data-field rx="1" />
                    <path data-half />
                    <polyline data-track points="" />
                    <circle data-start cx="0" cy="0" r="5" /><circle data-end cx="0" cy="0" r="6" />
                  </svg>
                  <figcaption>试跑轨迹 · <span class="ac-start-key">○ 起点</span> → <span>● 终点</span></figcaption>
                </figure>
                <p class="ac-result-note" data-tryout-note></p>
              </div>
            </li>
          </ol>
          <section class="ac-comparison ac-history" data-history hidden>
            <h3>步态成长记录</h3>
            <p>最近 8 轮已评测的步态，按训练时间倒序排列。试跑取每轮最后一次成绩。</p>
            <table>
              <thead><tr><th>训练时间</th><th>成功率</th><th>跌倒率</th><th>试跑距离</th></tr></thead>
              <tbody data-history-rows></tbody>
            </table>
          </section>
        </section>
        <aside class="ac-studio" aria-labelledby="ac-studio-title">
          <p class="ac-eyebrow">02 / TEAM TACTICS</p>
          <h2 id="ac-studio-title" tabindex="-1">球队战术编辑</h2>
          <p>在 EFC Studio 的蓝图编辑器里编排球队决策。打开本机示例项目，从选球、跑位和射门等行为开始。</p>
          <div class="ac-diagram" aria-hidden="true"><span>感知</span><i></i><span>决策</span><i></i><span>技能</span></div>
          <button type="button" data-action="open-studio" disabled>在 EFC Studio 打开 <span aria-hidden="true">↗</span></button>
          <p class="ac-studio-note" data-studio-note>在 VS Code 中使用 EFC Studio 扩展。</p>
        </aside>
      </div>
    </div>`;
  host.append(root);
  const $ = selector => root.querySelector(selector);
  let state = null, operation = null, error = "", timer, session = 0, refreshKey = 0, keptRun;
  const buttons = Object.fromEntries(Object.keys(actions).map(action => [action, $(`[data-action="${action}"]`)]));

  function renderComparison(evaluation) {
    $("[data-comparison]").hidden = !evaluation;
    if (!evaluation) return;
    const { lab, arena } = evaluation;
    text($("[data-comparison-caption]"), Number.isFinite(lab?.episodes) ? `Lab 仿真对照 · ${count(lab.episodes)} 回合 / 策略` : "Lab 仿真对照");
    const body = $("[data-comparison] tbody");
    const rows = evaluationRows(lab), key = JSON.stringify(rows);
    if (body.dataset.key !== key) {
      body.replaceChildren(...rows.map(row => {
        const tr = node("tr");
        const th = node("th", row.label);
        th.scope = "row";
        tr.append(th, node("td", row.baseline), node("td", row.candidate));
        return tr;
      }));
      body.dataset.key = key;
    }
    const tied = Number.isFinite(lab?.success_rate) && Number.isFinite(lab?.fall_rate) &&
      lab.success_rate === lab.zero_residual?.success_rate && lab.fall_rate === lab.zero_residual?.fall_rate;
    text($("[data-comparison-note]"), tied ? "这组评测的成功率与跌倒率相同。" : "两列使用同一评测任务和种子。");
    const arenaOutcome = arena?.success === true ? " · 已通过" : arena?.success === false ? " · 未通过" : "";
    text($("[data-arena-evaluation]"), arena && Number.isFinite(arena.forward_displacement_m) ?
      `Arena 仿真验证${arenaOutcome} · ${seconds(arena.sim_time_s)} · 修正技能向前移动 ${meters(arena.forward_displacement_m)}` : "");
  }

  function renderTryout(result) {
    $("[data-tryout]").hidden = !result;
    if (!result) return;
    text($("[data-distance]"), meters(result.forward_displacement_m));
    text($("[data-seconds]"), seconds(result.sim_time_s));
    text($("[data-touches]"), count(result.touch_substeps));
    const { field, coords } = trajectoryLayout(result.trajectory, result.field);
    $("[data-trajectory]").hidden = coords.length < 2;
    if (coords.length >= 2) {
      for (const [key, value] of Object.entries(field)) $("[data-field]").setAttribute(key, value);
      $("[data-half]").setAttribute("d", `M170 ${field.y}v${field.height}`);
      $("[data-track]").setAttribute("points", coords.map(point => point.join(",")).join(" "));
      for (const [selector, [x, y]] of [["[data-start]", coords[0]], ["[data-end]", coords.at(-1)]]) {
        $(selector).setAttribute("cx", x);
        $(selector).setAttribute("cy", y);
      }
    }
    const metrics = [];
    if (Number.isFinite(result.executed_ticks)) metrics.push(`${count(result.executed_ticks)} 次技能执行`);
    if (Number.isFinite(result.below_fall_threshold_ticks)) metrics.push(`${count(result.below_fall_threshold_ticks)} 次低于站立阈值`);
    if (Array.isArray(result.score) && result.score.length === 2 && result.score.every(Number.isFinite)) metrics.push(`比分 ${result.score.join(" : ")}`);
    text($("[data-tryout-note]"), metrics.join(" · "));
  }

  function render() {
    const { run, studio, project, active, last } = state || {};
    const running = operation || active?.action;
    const allowed = academyActions(error ? null : state, operation);
    for (const [action, button] of Object.entries(buttons)) {
      button.disabled = !allowed[action];
      button.setAttribute("aria-busy", String(running === action));
    }
    text(buttons.train, run?.train ? "新一轮训练" : "开始训练");
    text(buttons.tryout, run?.tryout ? "再次试跑" : "上场试跑");
    const connection = $("[data-connection]");
    connection.dataset.online = String(state?.available === true && !error);
    text(connection, error ? "连接中断" : !state ? "正在连接本机训练场…" : state.available ? "本机训练可用" : "本机训练不可用");
    const status = $("[data-status]");
    const failed = ["failed", "error", "cancelled", "canceled"].includes(last?.state);
    const notice = error || (running && actions[running] ? `${actions[running]}中… 可以返回主菜单，当前作业会继续。` :
      failed ? `${actions[last.action] || "操作"}未完成：${last.message || "请重试。"}` :
      last?.action === "open-studio" ? last.message || "已请求在 VS Code 中打开球队项目。" : state?.available ? "" : state?.message || "");
    status.dataset.error = String(Boolean(error || failed));
    text(status, notice);
    const retry = $("[data-retry]");
    retry.hidden = !error && (!state || state.available);
    text(retry, error ? "重新连接" : "重新检查环境");
    $("[data-project]").hidden = $("[data-project-tag]").hidden = !project;
    if (project) {
      text($("[data-project-name]"), [project.name, project.task].filter(Boolean).join(" · "));
      text($("[data-project-method]"), `${project.base_policy || "T2 原步态"} + PPO 关节修正`);
      if (Number.isFinite(project.steps)) text($("[data-train-hint]"), `训练 ${count(project.steps)} 步，学习叠加在现有 T2 步态上的关节修正。`);
      if (Number.isFinite(project.episodes) && Number.isFinite(project.seconds))
        text($("[data-eval-hint]"), `用 ${count(project.episodes)} 回合比较两种策略，再做 ${count(project.seconds)} 秒 Arena 验证。`);
      if (Number.isFinite(project.seconds)) text($("[data-tryout-hint]"), `装载技能后，在 Arena 中实际试跑 ${count(project.seconds)} 秒。`);
    }
    for (const action of steps) {
      const li = $(`[data-step="${action}"]`);
      const done = Boolean(run?.[fields[action]]);
      li.dataset.stage = running === action ? "running" : done ? "done" : allowed[action] ? "ready" : "waiting";
      text(li.querySelector("[data-state]"), running === action ? "进行中" : done ? "已完成" : allowed[action] ? "可开始" : "待完成");
    }
    const train = run?.train;
    $("[data-training]").hidden = !train;
    if (train) text($("[data-training]"), `已训练 ${count(train.steps)} 步 · 种子 ${count(train.seed)} · 用时 ${seconds(train.seconds)}`);
    renderComparison(run?.evaluation);
    const history = state?.history || [];
    const rows = $("[data-history-rows]");
    $("[data-history]").hidden = !history.length;
    const historyKey = JSON.stringify(history);
    if (rows.dataset.key !== historyKey) {
      rows.replaceChildren(...history.map(item => {
        const stamp = item.id.slice(8, 23);
        const date = new Date(stamp.replace(/(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)(\d\d)/, "$1-$2-$3T$4:$5:$6Z"));
        const label = date.toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
        const tr = node("tr");
        tr.append(node("th", label), node("td", percentage(item.success)), node("td", percentage(item.falls)),
          node("td", meters(item.distance)));
        return tr;
      }));
      rows.dataset.key = historyKey;
    }
    const adopted = run?.adoption;
    const keep = $("[data-keep]");
    $("[data-choice]").hidden = !run?.evaluation;
    keep.hidden = !!adopted;
    keep.disabled = !allowed.adopt || keptRun === run?.id;
    text($("[data-decision]"), adopted ? `${adopted.skill_name || "新技能"} 已装入本轮训练项目。` :
      keptRun && keptRun === run?.id ? "已选择保留原步态，仍可随时采用本轮技能。" : "当前仍使用原步态。采用只影响本轮训练项目。");
    text($("[data-studio-note]"), studio?.available ? `${studio.label || "球队示例项目"} · 在 VS Code 中使用 EFC Studio 扩展。` :
      studio?.message || "需要本机 VS Code、EFC Studio 扩展和球队示例项目。");
    $("[data-previous-tryout]").hidden = running !== "tryout";
    renderTryout(run?.tryout);
  }

  function schedule() {
    clearTimeout(timer);
    if (!root.hidden && (state?.busy || state?.active || operation || error && state?.available))
      timer = setTimeout(refresh, error ? 3000 : 900);
  }

  async function refresh() {
    clearTimeout(timer);
    const visit = session, refreshId = ++refreshKey;
    try {
      const snapshot = await request();
      if (visit !== session || refreshId !== refreshKey) return;
      state = snapshot;
      error = "";
    } catch (err) {
      if (visit !== session || refreshId !== refreshKey) return;
      error = err.message;
    }
    render();
    schedule();
  }

  async function start(action) {
    if (root.hidden || !academyActions(error ? null : state, operation)[action]) return;
    // Disregard any GET that was dispatched before the mutation. The next
    // snapshot comes from the server after the action has been accepted.
    ++refreshKey;
    clearTimeout(timer);
    operation = action;
    render();
    try {
      await request(action);
      operation = null;
      if (!root.hidden) await refresh();
    } catch (err) {
      operation = null;
      if (!root.hidden) {
        await refresh();
        if (!error) {
          const status = $("[data-status]");
          status.dataset.error = "true";
          text(status, err.message);
        }
      }
    }
  }

  for (const [action, button] of Object.entries(buttons)) button.addEventListener("click", () => void start(action));
  $("[data-retry]").addEventListener("click", () => void refresh());
  $("[data-keep]").addEventListener("click", () => {
    if (!academyActions(state, operation).adopt || !state.run?.id) return;
    keptRun = state.run.id;
    render();
    buttons.adopt.focus({ preventScroll: true });
  });
  $("[data-exit]").addEventListener("click", exit);
  $("[data-tactics]").addEventListener("click", () => $("#ac-studio-title").focus());
  document.addEventListener("keydown", event => {
    if (!root.hidden && event.key === "Escape" && !event.defaultPrevented && !document.querySelector("dialog[open]")) {
      event.preventDefault();
      exit();
    }
  });
  return { show(value) {
    if (root.hidden === !value) return;
    root.hidden = !value;
    ++session;
    clearTimeout(timer);
    if (value) {
      state = null;
      error = "";
      render();
      $("#academy-title").focus();
      void refresh();
    }
  } };
}
