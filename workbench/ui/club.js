const storageKey = "efc.arena.club.v1";
const badges = {
  shield: ["盾牌", "M16 10l4 4v4c0 3-2 5-4 6-2-1-4-3-4-6v-4z"],
  bolt: ["闪电", "M17 8l-7 10h5l-1 7 8-11h-5z"],
  star: ["星芒", "m16 8 2.5 5.5 6 1-4.3 4.2 1 6-5.2-2.9-5.2 2.9 1-6-4.3-4.2 6-1z"],
};
const defaults = {
  teamName: "我的俱乐部", playerName: "本地球员", badge: "shield",
  primaryColor: "#1460be", secondaryColor: "#d8ff72",
};
const text = (value, limit) => typeof value === "string" ? value.trim().slice(0, limit) : "";
const color = (value, fallback) => typeof value === "string" && /^#[0-9a-f]{6}$/i.test(value) ? value.toLowerCase() : fallback;

function normalizeProfile(input) {
  return {
    teamName: text(input?.teamName, 24) || defaults.teamName,
    playerName: text(input?.playerName, 18) || defaults.playerName,
    badge: typeof input?.badge === "string" && Object.hasOwn(badges, input.badge) ? input.badge : defaults.badge,
    primaryColor: color(input?.primaryColor, defaults.primaryColor),
    secondaryColor: color(input?.secondaryColor, defaults.secondaryColor),
  };
}

const count = value => Number.isSafeInteger(value) && value >= 0;
const pair = (value, valid) => Array.isArray(value) && value.length === 2 && valid(value[0]) && valid(value[1]);
const date = value => typeof value === "string" && Number.isFinite(Date.parse(value)) ?
  new Date(value).toISOString() : null;

function normalizeResult(input) {
  if (typeof input?.id !== "string" || !input.id.trim() || !pair(input.score, count) ||
      (input.side !== 0 && input.side !== 1) || !Number.isFinite(input.duration) || input.duration < 0) return null;
  return {
    id: input.id, score: [...input.score], side: input.side, duration: input.duration,
    touches: count(input.touches) ? input.touches : null,
    teamTouches: pair(input.teamTouches, n => count(n) || n === null) ? [...input.teamTouches] : [null, null],
    playedAt: date(input.playedAt),
    opponentName: text(input.opponentName, 24),
  };
}

export function createClubStore(storage) {
  let profile = { ...defaults }, history = new Map(), sessionOnly = false;
  function reload() {
    if (sessionOnly) return;
    let raw;
    try { raw = storage.getItem(storageKey); }
    catch { sessionOnly = true; return; }
    let saved;
    try { saved = JSON.parse(raw); }
    catch { return; }
    profile = normalizeProfile(saved?.profile);
    history = new Map();
    for (const result of Array.isArray(saved?.history) ? saved.history : []) {
      const match = normalizeResult(result);
      if (match && !history.has(match.id)) history.set(match.id, match);
    }
  }
  function persist() {
    try {
      storage.setItem(storageKey, JSON.stringify({ profile, history: [...history.values()] }));
      sessionOnly = false;
    } catch { sessionOnly = true; }
  }
  reload();
  return {
    reload,
    profile: () => ({ ...profile }),
    history: () => [...history.values()].map(item => ({
      ...item, score: [...item.score], teamTouches: [...item.teamTouches],
    })).reverse(),
    get sessionOnly() { return sessionOnly; },
    saveProfile(value) {
      reload();
      profile = normalizeProfile({ ...profile, ...value });
      persist();
    },
    record(value) {
      const result = normalizeResult(value);
      if (!result) return false;
      reload();
      const previous = history.get(result.id);
      if (previous) {
        // A later snapshot for the same match can complete telemetry. The
        // authoritative finish, player side and time come from the first report.
        if (previous.side !== result.side ||
            previous.score.some((goal, i) => goal !== result.score[i]) || previous.duration !== result.duration) return false;
        result.touches ??= previous.touches;
        result.teamTouches = result.teamTouches.map((n, i) => n ?? previous.teamTouches[i]);
        Object.assign(previous, {
          touches: result.touches, teamTouches: result.teamTouches, opponentName: result.opponentName || previous.opponentName,
        });
      } else {
        result.playedAt ??= new Date().toISOString();
        history.set(result.id, result);
      }
      persist();
      return true;
    },
  };
}

export function clubCrest(badge, classes = "") {
  const glyph = typeof badge === "string" && Object.hasOwn(badges, badge) ? badges[badge] : badges.shield;
  const safeClasses = typeof classes === "string" ? classes.replace(/[^\w -]/g, "") : "";
  return `<svg class="${safeClasses}" viewBox="0 0 32 32" aria-hidden="true">
    <path class="club-crest-base" d="M16 2.5 27 7v9c0 6-4.7 10.3-11 13.5C9.7 26.3 5 22 5 16V7z"/>
    <path class="club-crest-icon" d="${glyph[1]}"/></svg>`;
}

const jersey = `<svg viewBox="0 0 112 104" aria-hidden="true">
  <path class="club-shirt-base" d="m40 8-19 7L5 40l17 10 9-12-2 56h54l-2-56 9 12 17-10-16-25-19-7c-3 9-9 13-16 13s-13-4-16-13Z"/>
  <path class="club-shirt-stripe" d="M47 19c2 2 6 3 9 3s7-1 9-3v74H47zm-28 9-5 7 14 9 5-7zm74 0 5 7-14 9-5-7z"/>
  <path class="club-shirt-line" d="M41 9c3 8 9 13 15 13s12-5 15-13M31 38l1-10m49 10-1-10M31 92h50"/></svg>`;

const formatTime = duration => {
  const seconds = Math.floor(duration);
  return `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
};
const formatDate = new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric" });
const outcome = ({ score, side }) => Math.sign(score[side] - score[1 - side]);
const node = (tag, className, label) => {
  const item = document.createElement(tag);
  item.className = className;
  if (label != null) item.textContent = label;
  return item;
};

export function createClub() {
  let storage;
  try { storage = window.localStorage; } catch { /* Browser storage may be disabled. */ }
  const store = createClubStore(storage);
  const panel = document.createElement("dialog");
  panel.id = "club";
  panel.setAttribute("aria-labelledby", "club-title");
  panel.innerHTML = `
    <header class="club-head">
      <div><span class="club-kicker">EFC ARENA / CLUB</span><h2 id="club-title">我的俱乐部</h2></div>
      <button class="icon-button" type="button" aria-label="关闭" title="关闭" autofocus>
        <img src="/icons/x.svg" alt="">
      </button>
    </header>
    <div class="club-content">
      <section class="club-kit" aria-labelledby="club-kit-title">
        <h3 id="club-kit-title">球队与球衣</h3>
        <div class="club-preview">
          <div class="club-identity">
            <div class="club-badge"></div>
            <div class="club-identity-text"><strong data-preview-team></strong><span data-preview-player></span></div>
          </div>
          <div class="club-jersey">${jersey}</div>
        </div>
        <form class="club-form">
          <div class="club-pair">
            <label>球队名称<input name="teamName" type="text" maxlength="24" required></label>
            <label>球员昵称<input name="playerName" type="text" maxlength="18" required></label>
          </div>
          <fieldset class="club-badges"><legend>队徽</legend>
            <div>${Object.entries(badges).map(([badge, [label]]) =>
              `<label><input name="badge" type="radio" value="${badge}"><span>${clubCrest(badge)}${label}</span></label>`).join("")}</div>
          </fieldset>
          <div class="club-pair club-colors">
            <label>球衣主色<input name="primaryColor" type="color"></label>
            <label>饰边颜色<input name="secondaryColor" type="color"></label>
          </div>
          <button class="club-save" type="submit">保存档案</button>
        </form>
      </section>
      <section class="club-record" aria-labelledby="club-record-title">
        <h3 id="club-record-title">比赛记录</h3>
        <p class="club-muted">快速比赛踢完后，比分与数据会自动记在这里。</p>
        <div class="club-totals" aria-label="胜平负"></div>
        <ul class="club-matches"></ul>
      </section>
    </div>
    <footer class="club-foot"><span>档案与记录仅保存在当前浏览器。</span><output role="status"></output></footer>`;
  document.body.append(panel);
  const $ = selector => panel.querySelector(selector);
  const form = $("form"), fields = form.elements, status = $("output");
  const listeners = new Set();
  let renderedBadge;
  function draft() {
    return Object.fromEntries(new FormData(form));
  }
  function preview(input) {
    const now = normalizeProfile(input);
    $(".club-preview").style.setProperty("--kit-primary", now.primaryColor);
    $(".club-preview").style.setProperty("--kit-secondary", now.secondaryColor);
    $("[data-preview-team]").textContent = now.teamName;
    $("[data-preview-player]").textContent = now.playerName;
    if (renderedBadge !== now.badge) {
      $(".club-badge").innerHTML = clubCrest(now.badge);
      renderedBadge = now.badge;
    }
  }
  function showHistory() {
    const history = store.history();
    const counts = [0, 0, 0];
    for (const match of history) counts[1 - outcome(match)]++;
    $(".club-totals").replaceChildren(...["胜", "平", "负"].map((label, i) => {
      const tile = node("div", "club-total");
      tile.append(node("strong", "", counts[i]), node("span", "", label));
      return tile;
    }));
    $(".club-matches").replaceChildren(...history.slice(0, 20).map(match => {
      const { score, side, touches, teamTouches, duration, opponentName, playedAt } = match;
      const entry = node("li", "club-match"), left = node("div", "club-match-name"), right = node("div", "club-match-score");
      entry.dataset.outcome = String(outcome(match));
      const time = node("time", "club-muted", playedAt && formatDate.format(new Date(playedAt)));
      if (playedAt) time.dateTime = playedAt;
      left.append(node("strong", "", opponentName || (side === 0 ? "红方" : "蓝方")), time);
      right.append(node("strong", "", `${score[side]} : ${score[1 - side]}`), node("span", "club-muted", formatTime(duration)));
      const detail = [`我的触球 ${touches ?? "—"}`];
      if (teamTouches.some(n => n !== null)) detail.push(`全队 ${teamTouches[side] ?? "—"} : ${teamTouches[1 - side] ?? "—"}`);
      entry.append(left, right, node("div", "club-match-detail", detail.join("　·　")));
      return entry;
    }));
    if (!history.length) $(".club-matches").append(node("li", "club-empty", "还没有比赛记录。"));
    else if (history.length > 20) $(".club-matches").append(node("li", "club-empty", "显示最近 20 场比赛。"));
  }
  function note(success = "") {
    status.textContent = store.sessionOnly ? "浏览器存储暂不可用，改动仅保留在当前页面。" : success;
  }
  function populate() {
    const saved = store.profile();
    for (const [name, value] of Object.entries(saved)) fields.namedItem(name).value = value;
    preview(saved);
  }
  function saveProfile(value) {
    store.saveProfile(value);
    if (panel.open) {
      populate();
      note("档案已保存。");
    }
    for (const callback of listeners) callback(store.profile());
  }
  $(".club-head button").onclick = () => panel.close();
  form.addEventListener("input", () => {
    note();
    preview(draft());
  });
  form.addEventListener("submit", event => {
    event.preventDefault();
    saveProfile(draft());
  });
  return {
    open() {
      if (panel.open) return;
      store.reload();
      populate();
      showHistory();
      note();
      panel.showModal();
    },
    record(summary) {
      const saved = store.record(summary);
      if (saved && panel.open) {
        showHistory();
        if (store.sessionOnly) note();
      }
      return saved;
    },
    profile: store.profile,
    applyProfile({ teamName, badge, primaryColor, secondaryColor }) {
      saveProfile({ teamName, badge, primaryColor, secondaryColor });
    },
    onChange(callback) {
      listeners.add(callback);
      return () => listeners.delete(callback);
    },
  };
}
