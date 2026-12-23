import { clubCrest } from "./club.js";
import { recordedFrames } from "./matchday.js";
import { atTime } from "./timeline.js";

const teamNames = { 1: "蓝方", 2: "红方" };
const roomStates = { waiting: "等待球员", playing: "比赛中", finished: "已结束" };
const seatStates = { human: "已入场", ai: "电脑球员 · 可接替", open: "空位" };
const badges = new Set(["shield", "bolt", "star"]);
const storageKey = "efc.community.follows.v1";
const refreshMs = 4000;
const teamSizes = Array.from({ length: 11 }, (_, index) => index + 1);
const pitches = [
  ["compact", "小型球场", "12 × 8 米"],
  ["stadium", "标准球场", "22 × 14 米"],
  ["beijing2026", "北京 2026", "22 × 14 米"],
  ["fifa", "FIFA", "105 × 68 米"],
  ["custom", "自定义长宽"],
];

function node(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text != null) el.textContent = text;
  return el;
}

function button(text, className = "") {
  const el = node("button", className, text);
  el.type = "button";
  return el;
}

function link(text, href) {
  const el = node("a", "rh-button", text);
  el.href = href;
  return el;
}

function roomAddress(value, base) {
  if (typeof value !== "string" || !value.trim()) return null;
  try {
    const source = new URL(base);
    const url = new URL(value, source);
    const loopback = host => ["localhost", "127.0.0.1", "[::1]"].includes(host);
    const sameHost = url.hostname === source.hostname || (loopback(url.hostname) && loopback(source.hostname));
    if (!sameHost || !/^https?:$/.test(url.protocol) || url.username || url.password) return null;
    return url;
  } catch { return null; }
}

export function roomSeatLink(room, seatId, base) {
  const seat = room.seats?.find(entry => entry.seat === seatId);
  if (room.state === "finished" || !seatId || !["ai", "open"].includes(seat?.status)) return null;
  const url = roomAddress(room.url, base);
  if (!url) return null;
  url.searchParams.set("seat", seat.seat);
  return url.href;
}

export function clubCard(value) {
  if (!value || typeof value.name !== "string" || !value.name.trim() || !badges.has(value.crest)) return null;
  const color = hex => typeof hex === "string" && /^#[0-9a-f]{6}$/i.test(hex);
  if (!color(value.primary) || !color(value.secondary)) return null;
  const { crest, primary, secondary } = value;
  return { name: value.name.trim(), crest, primary, secondary };
}

function crest(card) {
  const icon = node("span", "rh-crest");
  icon.setAttribute("aria-hidden", "true");
  icon.style.setProperty("--club-primary", card.primary);
  icon.style.setProperty("--club-secondary", card.secondary);
  icon.innerHTML = clubCrest(card.crest);
  return icon;
}

function clipLabel(clip) {
  const sec = Math.max(0, Math.floor(Number(clip.clock) || 0));
  const clock = `${String(Math.floor(sec / 60)).padStart(2, "0")}:${String(sec % 60).padStart(2, "0")}`;
  const team = teamNames[clip.team + 1] || "";
  const kind = clip.kind === "goal" ? "进球" : clip.kind === "corner" || clip.kind === "out" ? "角球" : "精彩时刻";
  return `${clock} · ${team}${kind}${Array.isArray(clip.score) ? ` · ${clip.score.join(" : ")}` : ""}`;
}

async function request(url, { body, signal } = {}) {
  // Large squads load a motion controller for every player before returning.
  const timeout = AbortSignal.timeout(url === "/api/rooms" && body ? 90000 : 15000);
  const response = await fetch(url, {
    method: body === undefined ? "GET" : "POST",
    cache: "no-store",
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const failure = await response.json().catch(() => ({}));
    throw Error(failure.error || String(response.status));
  }
  return response.json();
}

function readFollows() {
  try {
    const ids = JSON.parse(localStorage.getItem(storageKey));
    return new Set(Array.isArray(ids) ? ids.filter(id => typeof id === "string") : []);
  } catch { return new Set(); }
}

const detailPath = id => `/api/community/${encodeURIComponent(id)}`;
const controls = "button:not(:disabled), a[href], input:not(:disabled), select:not(:disabled)";

export function matchSummary(match) {
  if (!match) return "";
  const { players_per_team: count, duration_s: seconds, opening_team: opening, pitch, field_length: length, field_width: width } = match;
  const parts = [];
  if (teamSizes.includes(count)) parts.push(`${count} 对 ${count}`);
  if (Number.isInteger(seconds) && seconds > 0) parts.push(seconds % 60 ? `${seconds} 秒` : `${seconds / 60} 分钟`);
  if (teamNames[opening]) parts.push(`${teamNames[opening]}开球`);
  const field = pitches.find(([id]) => id === pitch);
  if (field) {
    const dimensions = [length, width].every(value => Number.isFinite(value) && value > 0) ? `${length} × ${width} 米` : field[2];
    parts.push([pitch === "custom" ? "自定义球场" : field[1], dimensions].filter(Boolean).join(" "));
  }
  return parts.join(" · ");
}

export function createRoomsHub(host, { onBack, playRoom, getClub, importClub, defaultDuration } = {}) {
  const root = node("main", "rooms-hub");
  root.hidden = true;
  root.setAttribute("aria-labelledby", "rh-title");
  root.innerHTML = `
    <header class="rh-top">
      <div class="rh-brand"><img src="/mark.svg" width="34" height="34" alt=""> EFC ARENA</div>
      <button type="button" data-back>‹ 主菜单</button>
    </header>
    <nav class="rh-nav" aria-label="对战与社区">
      <button type="button" data-tab="rooms">多人对战</button>
      <button type="button" data-tab="community">社区</button>
    </nav>
    <div class="rh-intro">
      <p data-kicker class="rh-kicker"></p>
      <h1 id="rh-title"></h1>
      <p data-intro></p>
    </div>
    <section class="rh-panel" data-panel="rooms" aria-label="对战大厅">
      <div class="rh-action rh-room-entry">
        <div><h2>自定义比赛</h2><p>选择人数、时长、开球方和场地，再邀请同一台电脑上的玩家入场。</p></div>
        <button type="button" data-open-create class="rh-primary" aria-haspopup="dialog">创建房间</button>
      </div>
      <div class="rh-toolbar"><h2>开放房间</h2><button type="button" data-refresh="rooms">刷新</button></div>
      <div class="rh-list" data-list="rooms"></div>
    </section>
    <section class="rh-panel" data-panel="community" aria-label="社区作品" hidden>
      <div class="rh-action">
        <div class="rh-share">
          <h2>分享你的作品</h2>
          <div class="rh-actions">
            <button type="button" data-publish-club class="rh-primary">分享我的俱乐部</button>
            <button type="button" data-pick-replay aria-expanded="false">分享比赛回放</button>
          </div>
          <form class="rh-actions" data-replay-form hidden>
            <label>本机比赛片段 <select name="clip" aria-label="本机比赛片段" required></select></label>
            <button type="submit" class="rh-primary">发布回放</button>
          </form>
        </div>
      </div>
      <div class="rh-toolbar"><h2>社区作品</h2>
        <div class="rh-actions">
          <button type="button" data-followed aria-pressed="false">仅看订阅</button>
          <button type="button" data-refresh="community">刷新</button>
        </div>
      </div>
      <div class="rh-list" data-list="community"></div>
    </section>
    <p class="rh-notice" role="status"></p>
    <dialog class="rh-dialog rh-create-dialog" data-create-dialog aria-labelledby="rh-create-title">
      <div class="rh-dialog-head"><h2 id="rh-create-title">自定义比赛</h2><button type="button" data-close>取消</button></div>
      <form class="rh-create-form" data-create>
        <fieldset class="rh-create-options" data-create-options aria-label="比赛设置">
          <label class="rh-wide">房间名 <input name="name" maxlength="48" placeholder="例如：周末对抗" autocomplete="off" required autofocus></label>
          <label>比赛人数
            <select name="players_per_team">${teamSizes.map(n =>
              `<option value="${n}"${n === 2 ? " selected" : ""}>${n} 对 ${n}</option>`).join("")}</select>
          </label>
          <label>比赛时长（秒）
            <input name="duration_s" type="number" inputmode="numeric" min="60" max="900" step="1" value="180" required>
          </label>
          <label>开球方
            <select name="opening_team"><option value="1">蓝方</option><option value="2">红方</option></select>
          </label>
          <label>球场 <select name="pitch"></select></label>
          <fieldset class="rh-dimensions rh-wide" data-dimensions hidden>
            <legend>球场尺寸</legend>
            <label>长度（米） <input name="field_length" type="number" inputmode="decimal" min="8" max="105" step="any" value="22" required></label>
            <label>宽度（米） <input name="field_width" type="number" inputmode="decimal" min="5" max="68" step="any" value="14" required></label>
          </fieldset>
        </fieldset>
        <p class="rh-notice" data-create-notice role="status"></p>
        <button class="rh-primary" type="submit">创建比赛</button>
      </form>
    </dialog>
    <dialog class="rh-dialog" data-import-dialog aria-labelledby="rh-import-title">
      <div class="rh-dialog-head"><h2 id="rh-import-title">采用俱乐部卡</h2><button type="button" data-close>取消</button></div>
      <p data-import-name></p>
      <p>这会替换本机俱乐部的队名、队徽和队色。你的球员名会保留。</p>
      <button type="button" data-import-confirm class="rh-primary">应用到我的俱乐部</button>
      <p role="status" data-import-status></p>
    </dialog>
    <dialog class="rh-dialog rh-replay" data-replay-dialog aria-labelledby="rh-replay-title">
      <div class="rh-dialog-head"><h2 id="rh-replay-title">社区回放</h2><button type="button" data-close>关闭</button></div>
      <div class="rh-replay-picture"></div>
      <div class="rh-replay-rail">
        <progress value="0" max="1" aria-label="回放进度"></progress>
        <button type="button" data-restart disabled>重播</button>
      </div>
      <p role="status" data-replay-status></p>
    </dialog>`;
  host.append(root);
  const $ = selector => root.querySelector(selector);
  const back = $("[data-back]");
  const notice = $(".rh-notice");
  const createForm = $("[data-create]");
  const createDialog = $("[data-create-dialog]");
  const createTrigger = $("[data-open-create]");
  const createButton = createForm.querySelector("button[type=submit]");
  const createCancel = createDialog.querySelector("[data-close]");
  const createNotice = $("[data-create-notice]");
  const createOptions = $("[data-create-options]");
  const dimensions = $("[data-dimensions]");
  const { name, pitch, players_per_team: players, duration_s: duration, opening_team: opening, field_length: length, field_width: width } =
    createForm.elements;
  for (const [id, label, size] of pitches)
    pitch.add(new Option(size ? `${label} · ${size}` : label, id, id === "stadium", id === "stadium"));
  const roomList = $('[data-list="rooms"]');
  const itemList = $('[data-list="community"]');
  const followed = $("[data-followed]");
  const publishClub = $("[data-publish-club]");
  const pickReplay = $("[data-pick-replay]");
  const replayForm = $("[data-replay-form]");
  const replayPicker = replayForm.elements.clip;
  const replayPublish = replayForm.querySelector("button");
  const importDialog = $("[data-import-dialog]");
  const importConfirm = $("[data-import-confirm]");
  const replayDialog = $("[data-replay-dialog]");
  const replayPicture = $(".rh-replay-picture");
  const replayStatus = $("[data-replay-status]");
  const replayProgress = replayDialog.querySelector("progress");
  const replayRestart = $("[data-restart]");
  const listState = { rooms: [], community: [] };
  const follows = readFollows();
  let controller, view, timer, requestCount = 0, listReady = false;
  let onlyFollowed = false, importData, importTrigger, replayRun, replayRenderer, animation, replayEpoch = 0;
  let menuFocus = false, createOpened = false;

  function message(text, error = false) {
    notice.textContent = text;
    notice.toggleAttribute("data-error", error);
  }

  function keyed(el, key) {
    el.dataset.focusKey = key;
    return el;
  }

  function replace(list, children, fallback) {
    const key = list.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
    list.replaceChildren(...children);
    if (key) ([...list.querySelectorAll("[data-focus-key]")].find(el => el.dataset.focusKey === key) || fallback)?.focus();
  }

  function drawRooms() {
    const cards = listState.rooms.map(room => {
      const card = node("article", "rh-card rh-room");
      card.dataset.room = room.id;
      const header = node("div", "rh-card-head");
      const title = keyed(node("h3", "", room.name), `room-${room.id}`);
      title.tabIndex = -1;
      const status = node("span", "rh-pill", roomStates[room.state] || "房间");
      status.dataset.roomState = room.state;
      const occupied = room.seats?.filter(seat => seat.status === "human").length || 0;
      header.append(title, status);
      card.append(header, node("p", "rh-meta", `${occupied} / ${room.seats?.length || 0} 位真人球员`));
      const rules = matchSummary(room.match);
      if (rules) card.append(node("p", "rh-meta rh-rules", rules));
      const teams = node("div", "rh-teams");
      for (const team of [1, 2]) {
        const seats = room.seats?.filter(seat => Number(seat.team) === team) || [];
        if (!seats.length) continue;
        const row = node("section", `rh-team rh-team-${team}`);
        row.append(node("h4", "", teamNames[team]));
        seats.forEach((seat, i) => {
          const href = roomSeatLink(room, seat.seat, location.href);
          const player = href ? link("", href) : node("span", "rh-seat-static");
          player.classList.add("rh-seat");
          player.append(node("b", "", `${seat.number ?? i + 1} 号`),
            node("span", "", seatStates[seat.status] || "暂不可用"));
          if (href) {
            keyed(player, `${room.id}-${seat.seat}`);
            player.setAttribute("aria-label", `加入 ${room.name}，${teamNames[team]} ${seat.number ?? i + 1} 号`);
            if (playRoom) player.onclick = event => {
              if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              playRoom({ room, seat: seat.seat, playerUrl: href });
            };
          }
          row.append(player);
        });
        teams.append(row);
      }
      if (teams.children.length) card.append(teams);
      const watch = roomAddress(room.watch_url, location.href);
      if (watch) card.append(keyed(link("观赛 ↗", watch.href), `watch-${room.id}`));
      return card;
    });
    replace(roomList, cards.length ? cards : [node("p", "rh-empty",
      listReady ? "还没有房间。创建一个房间，再从另一浏览器选择不同的席位。" : "正在读取房间…")], $('[data-refresh="rooms"]'));
  }

  function toggleFollow(item, control) {
    const id = String(item.id);
    if (follows.has(id)) follows.delete(id);
    else follows.add(id);
    try { localStorage.setItem(storageKey, JSON.stringify([...follows])); }
    catch { message("浏览器未保存订阅；离开页面后将丢失。", true); }
    if (onlyFollowed) drawCommunity();
    else {
      control.setAttribute("aria-pressed", String(follows.has(id)));
      control.textContent = follows.has(id) ? "取消订阅" : "订阅";
      control.setAttribute("aria-label", `${item.name} · ${control.textContent}`);
    }
  }

  function drawCommunity() {
    const selected = listState.community.filter(item => !onlyFollowed || follows.has(String(item.id)));
    const cards = selected.map(item => {
      const card = node("article", "rh-card rh-item");
      const isClub = item.kind === "club";
      const isReplay = item.kind === "replay";
      const head = node("div", "rh-item-head");
      const badge = isClub ? clubCard(item) : null;
      head.append(badge ? crest(badge) : node("span", "rh-item-mark", isClub ? "✦" : "▶"));
      const title = node("div");
      title.append(node("span", "rh-meta", isClub ? "俱乐部卡" : isReplay ? "比赛回放" : "作品"),
        node("h3", "", item.name));
      head.append(title);
      const actions = node("div", "rh-actions");
      const subscribe = keyed(button(follows.has(String(item.id)) ? "取消订阅" : "订阅"), `follow-${item.id}`);
      subscribe.setAttribute("aria-pressed", String(follows.has(String(item.id))));
      subscribe.setAttribute("aria-label", `${item.name} · ${subscribe.textContent}`);
      subscribe.onclick = () => toggleFollow(item, subscribe);
      actions.append(subscribe);
      if (isReplay || (isClub && importClub)) {
        const use = keyed(button(isClub ? "采用" : "播放回放"), `use-${item.id}`);
        use.onclick = () => isClub ? void prepareImport(item, use) : void showReplay(item);
        actions.append(use);
      }
      card.append(head, actions);
      return card;
    });
    const empty = listReady ? (onlyFollowed ? "暂无订阅。切回全部作品即可订阅。" : "还没有作品。可以分享俱乐部卡或比赛回放。")
      : "正在读取社区作品…";
    replace(itemList, cards.length ? cards : [node("p", "rh-empty", empty)], followed);
  }

  async function refresh({ silent = false } = {}) {
    if (!view) return;
    const page = view, scope = controller, revision = ++requestCount;
    const isRooms = page === "rooms";
    const refreshButton = $(`[data-refresh="${page}"]`);
    if (!silent) {
      refreshButton.setAttribute("aria-busy", "true");
      message("");
    }
    try {
      const result = await request(isRooms ? "/api/rooms" : "/api/community", { signal: scope.signal });
      if (scope.signal.aborted || revision !== requestCount) return;
      const items = isRooms ? result.rooms : result.items;
      if (!Array.isArray(items)) throw Error("list");
      if (!listReady || JSON.stringify(listState[page]) !== JSON.stringify(items)) {
        listReady = true;
        listState[page] = items;
        (isRooms ? drawRooms : drawCommunity)();
      }
    } catch {
      if (!scope.signal.aborted && revision === requestCount && !silent) {
        if (!listReady) {
          const list = isRooms ? roomList : itemList;
          list.replaceChildren(node("p", "rh-empty", "暂时无法加载。"));
        }
        message(isRooms ? "房间列表读取失败，请刷新重试。" : "社区作品读取失败，请刷新重试。", true);
      }
    } finally {
      if (scope.signal.aborted || revision !== requestCount) return;
      refreshButton.removeAttribute("aria-busy");
      clearTimeout(timer);
      if (isRooms) timer = setTimeout(() => void refresh({ silent: true }), refreshMs);
    }
  }

  function syncDimensions() {
    const custom = pitch.value === "custom";
    dimensions.hidden = dimensions.disabled = !custom;
  }
  pitch.onchange = syncDimensions;
  syncDimensions();

  function createMessage(text, error = false) {
    createNotice.textContent = text;
    createNotice.toggleAttribute("data-error", error);
  }

  function createMatch() {
    if (view !== "rooms" || createDialog.open) return;
    if (!createOpened) {
      const seconds = defaultDuration?.();
      if (Number.isInteger(seconds) && seconds >= Number(duration.min) && seconds <= Number(duration.max)) duration.value = seconds;
      createOpened = true;
    }
    createMessage("");
    createDialog.showModal();
  }
  createTrigger.onclick = createMatch;
  createCancel.onclick = () => createDialog.close();
  createDialog.addEventListener("cancel", event => { if (createButton.disabled) event.preventDefault(); });
  name.oninput = () => name.setCustomValidity("");

  createForm.onsubmit = async event => {
    event.preventDefault();
    if (createButton.disabled) return;
    const scope = controller;
    const value = name.value.trim();
    if (!value) {
      name.setCustomValidity("请输入房间名。");
      name.reportValidity();
      return;
    }
    const match = { players_per_team: Number(players.value), duration_s: duration.valueAsNumber,
      opening_team: Number(opening.value), pitch: pitch.value };
    if (pitch.value === "custom") Object.assign(match, { field_length: length.valueAsNumber, field_width: width.valueAsNumber });
    createButton.disabled = createCancel.disabled = createOptions.disabled = true;
    createButton.setAttribute("aria-busy", "true");
    createButton.textContent = "正在创建…";
    createMessage(`正在准备球场和 ${match.players_per_team * 2} 名球员…`);
    try {
      const { room } = await request("/api/rooms", { body: { name: value, match }, signal: scope.signal });
      if (scope.signal.aborted) return;
      name.value = "";
      createDialog.close();
      listState.rooms = [room, ...listState.rooms.filter(entry => entry.id !== room.id)];
      listReady = true;
      drawRooms();
      message("房间已创建，选择席位即可入场。");
      [...roomList.querySelectorAll("[data-room]")].find(card => card.dataset.room === String(room.id))
        ?.querySelector("h3").focus();
      void refresh({ silent: true });
    } catch (error) {
      if (!scope.signal.aborted) {
        const errors = {
          rooms_full: "当前房间已满。空闲房间关闭后可再创建。",
          invalid_room: "请检查房间名与比赛设置。",
          invalid_match: "请检查比赛人数、时长和球场尺寸。",
        };
        createMessage(errors[error.message] || "房间创建失败，请重试。", true);
      }
    } finally {
      createButton.disabled = createCancel.disabled = createOptions.disabled = false;
      createButton.removeAttribute("aria-busy");
      createButton.textContent = "创建比赛";
      if (!scope.signal.aborted && createDialog.open && !createDialog.contains(document.activeElement)) createButton.focus();
    }
  };

  async function publish(body, trigger) {
    if (trigger.disabled) return;
    const scope = controller;
    trigger.disabled = true;
    message("正在发布…");
    try {
      const { item } = await request("/api/community", { body, signal: scope.signal });
      if (scope.signal.aborted) return;
      onlyFollowed = false;
      followed.setAttribute("aria-pressed", "false");
      listState.community = [item, ...listState.community.filter(entry => entry.id !== item.id)];
      listReady = true;
      drawCommunity();
      message("已发布到本机社区。");
      void refresh({ silent: true });
    } catch (error) {
      if (!scope.signal.aborted) {
        const errors = {
          community_full: "本机社区的作品数量已满。",
          clip_unavailable: "这段比赛片段已失效，请重新选择。", clip_too_large: "这段比赛片段太长，无法分享。",
        };
        message(errors[error.message] || "发布失败，请重试。", true);
      }
    } finally {
      trigger.disabled = false;
      if (!scope.signal.aborted && document.activeElement === document.body) trigger.focus();
    }
  }

  publishClub.onclick = () => {
    const card = clubCard(getClub?.());
    if (!card) return message("请先在俱乐部中建立你的俱乐部卡。", true);
    void publish({ kind: "club", data: card }, publishClub);
  };

  pickReplay.onclick = async () => {
    if (pickReplay.getAttribute("aria-expanded") === "true") {
      replayForm.hidden = true;
      pickReplay.setAttribute("aria-expanded", "false");
      return;
    }
    const scope = controller;
    message("正在读取本机比赛片段…");
    pickReplay.disabled = true;
    try {
      const state = await request("/api/match/state", { signal: scope.signal });
      if (scope.signal.aborted) return;
      const clips = state.stats?.highlights?.filter(clip => clip.id != null) || [];
      if (!clips.length) return message("当前比赛还没有可分享的精彩片段。");
      replayPicker.replaceChildren(...clips.slice().reverse().map(clip => new Option(clipLabel(clip), String(clip.id))));
      replayForm.hidden = false;
      pickReplay.setAttribute("aria-expanded", "true");
      message("");
      replayPicker.focus();
    } catch {
      if (!scope.signal.aborted) message("无法读取本机比赛片段，请重试。", true);
    } finally { pickReplay.disabled = false; }
  };
  replayForm.onsubmit = event => {
    event.preventDefault();
    if (replayPicker.value) void publish({ kind: "replay", clip_id: replayPicker.value }, replayPublish);
  };

  async function prepareImport(item, trigger) {
    const scope = controller;
    trigger.disabled = true;
    try {
      const result = await request(detailPath(item.id), { signal: scope.signal });
      if (scope.signal.aborted) return;
      importData = clubCard(result.item?.data);
      if (!importData || result.item.kind !== "club") throw Error("card");
      $("[data-import-name]").replaceChildren(crest(importData), node("b", "", importData.name));
      $("[data-import-status]").textContent = "";
      importTrigger = trigger;
      importDialog.showModal();
    } catch {
      if (!scope.signal.aborted) message("无法读取这张俱乐部卡，请重试。", true);
    } finally { trigger.disabled = false; }
  }

  importConfirm.onclick = async () => {
    if (!importData) return;
    importConfirm.disabled = true;
    try {
      const card = importData;
      await importClub(card);
      if (importDialog.open) importDialog.close();
      message(`已采用 ${card.name} 的俱乐部卡。`);
    } catch { $("[data-import-status]").textContent = "保存失败，请重试。"; }
    finally { importConfirm.disabled = false; }
  };

  function stopReplay() {
    replayEpoch++;
    replayRun = null;
    cancelAnimationFrame(animation);
    replayRenderer?.detach();
    replayRenderer = null;
  }

  async function showReplay(item) {
    stopReplay();
    const revision = replayEpoch;
    const current = () => revision === replayEpoch && replayDialog.open;
    replayStatus.textContent = "正在读取回放…";
    replayProgress.value = 0;
    replayRestart.disabled = true;
    replayDialog.showModal();
    try {
      const [{ item: entry }, { Arena }] = await Promise.all([
        request(detailPath(item.id), { signal: controller.signal }),
        import("./arena.js"),
      ]);
      if (!current()) return;
      const clip = entry?.data;
      const frames = recordedFrames(clip?.frames);
      if (entry?.kind !== "replay" || !clip?.game || frames.length < 2) throw Error("clip");
      const renderer = replayRenderer = new Arena(replayPicture, null, () => {}, {
        quality: "lite", shadows: false, standFocus: false, finish: "silver", fps: 40,
        distance: 10, angle: 38, smoothing: 90,
        reduced: matchMedia("(prefers-reduced-motion: reduce)").matches,
      });
      await renderer.attach(null, null, clip.game, { invalidate() {} });
      if (!current()) return;
      if (!renderer.rig) throw Error("renderer");
      renderer.setCamera("auto");
      const first = frames[0].sim_time, last = frames.at(-1).sim_time;
      const speed = .75;
      const caption = `${clipLabel(clip)} · 0.75×`;
      const renderFailed = () => {
        stopReplay();
        replayStatus.textContent = "三维球场无法加载。";
        replayRestart.disabled = true;
      };
      replayRun = () => {
        cancelAnimationFrame(animation);
        replayStatus.textContent = caption;
        const started = performance.now();
        let drawn = -Infinity;
        const draw = now => {
          if (!current()) return;
          if (now - drawn >= 24) {
            drawn = now;
            const time = Math.min(last, first + (now - started) * speed / 1000);
            renderer.latest = renderer.replay = atTime(frames, time);
            if (renderer.status === "error") return renderFailed();
            try { renderer.render(now); }
            catch { return renderFailed(); }
            if (renderer.status === "ready") replayProgress.value = (time - first) / (last - first);
            if (time === last) {
              if (renderer.status !== "ready") renderFailed();
              return;
            }
          }
          animation = requestAnimationFrame(draw);
        };
        animation = requestAnimationFrame(draw);
      };
      replayRestart.disabled = false;
      replayRun();
    } catch {
      if (current()) {
        stopReplay();
        replayStatus.textContent = "这段回放暂时无法播放。";
      }
    }
  }

  for (const dialog of [importDialog, replayDialog]) {
    dialog.querySelector("[data-close]").onclick = () => dialog.close();
  }
  importDialog.addEventListener("close", () => {
    if (view === "community" && !importDialog.open) importTrigger?.focus();
    importData = importTrigger = null;
  });
  replayDialog.addEventListener("close", stopReplay);
  replayRestart.onclick = () => replayRun?.();
  back.onclick = () => { hide(); onBack?.(); };
  for (const tab of root.querySelectorAll("[data-tab]")) tab.onclick = () => show(tab.dataset.tab);
  for (const action of root.querySelectorAll("[data-refresh]")) action.onclick = () => void refresh();
  followed.onclick = () => {
    onlyFollowed = !onlyFollowed;
    followed.setAttribute("aria-pressed", String(onlyFollowed));
    drawCommunity();
  };

  function menuItems() {
    const frame = root.querySelector("dialog[open]") || root;
    return [...frame.querySelectorAll(controls)].filter(el => el.getClientRects().length);
  }

  function moveFocus(step) {
    const buttons = menuItems();
    if (!buttons.length) return;
    const index = buttons.indexOf(document.activeElement);
    buttons[index < 0 ? (step < 0 ? buttons.length - 1 : 0) : (index + step + buttons.length) % buttons.length]?.focus();
  }

  root.addEventListener("focusin", event => {
    for (const el of root.querySelectorAll("[data-pad-focus]")) el.removeAttribute("data-pad-focus");
    if (menuFocus) event.target.setAttribute("data-pad-focus", "");
  });
  root.addEventListener("pointerdown", () => {
    menuFocus = false;
    for (const el of root.querySelectorAll("[data-pad-focus]")) el.removeAttribute("data-pad-focus");
  });
  root.addEventListener("keydown", event => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.defaultPrevented) return;
    if (event.key === "Escape" && !root.querySelector("dialog[open]")) {
      event.preventDefault();
      back.click();
    } else if (!event.target.matches("input, select") && !root.querySelector("dialog[open]")) {
      const step = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1 }[event.key];
      if (step) {
        event.preventDefault();
        moveFocus(step);
      }
    }
  });

  function hide() {
    controller?.abort();
    clearTimeout(timer);
    stopReplay();
    for (const dialog of root.querySelectorAll("dialog[open]")) dialog.close();
    root.hidden = true;
    view = null;
  }

  function show(page) {
    if (!["rooms", "community"].includes(page) || page === view) return;
    hide();
    view = page;
    controller = new AbortController();
    listReady = false;
    root.hidden = false;
    root.scrollTop = 0;
    const isRooms = page === "rooms";
    root.dataset.view = page;
    $("#rh-title").textContent = isRooms ? "多人对战" : "社区";
    $("[data-kicker]").textContent = isRooms ? "LOCAL MATCHES" : "EFC WORKSHOP";
    $("[data-intro]").textContent = isRooms
      ? "在这台电脑的不同浏览器或窗口选择不同席位，一起上场。"
      : "在本机服务器分享俱乐部卡与比赛回放。订阅保存在这个浏览器。";
    for (const panel of root.querySelectorAll("[data-panel]")) panel.hidden = panel.dataset.panel !== page;
    for (const tab of root.querySelectorAll("[data-tab]")) {
      if (tab.dataset.tab === page) tab.setAttribute("aria-current", "page");
      else tab.removeAttribute("aria-current");
    }
    for (const refresh of root.querySelectorAll("[data-refresh]")) refresh.removeAttribute("aria-busy");
    replayForm.hidden = true;
    pickReplay.setAttribute("aria-expanded", "false");
    publishClub.hidden = !getClub;
    if (isRooms) {
      roomList.replaceChildren(node("p", "rh-empty", "正在读取房间…"));
    } else {
      itemList.replaceChildren(node("p", "rh-empty", "正在读取社区作品…"));
    }
    back.focus({ preventScroll: true });
    void refresh();
  }

  function poll(pad, menu) {
    if (root.hidden) return false;
    const down = pad ? Array.from(pad.buttons, el => Boolean(el?.pressed)) : [];
    const active = pad && menu.index === pad.index && document.hasFocus() && !document.hidden;
    const pressed = i => active && down[i] && !menu.previous[i];
    const step = pressed(12) || pressed(14) ? -1 : pressed(13) || pressed(15) ? 1 : 0;
    const select = pressed(0), cancel = pressed(1);
    menu.index = pad?.index;
    menu.previous = down;
    if (step || select || cancel) {
      menuFocus = true;
      document.activeElement?.setAttribute("data-pad-focus", "");
    }
    if (cancel) {
      const dialog = root.querySelector("dialog[open]");
      if (dialog === createDialog && createButton.disabled) return true;
      if (dialog) dialog.close();
      else back.click();
    } else if (step) moveFocus(step);
    else if (select) {
      const active = document.activeElement;
      if (menuItems().includes(active)) active.click();
      else back.focus();
    }
    return true;
  }

  return { show, hide, poll, createMatch };
}
