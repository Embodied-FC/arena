import { clubCrest } from "./club.js";

export function createHome({ preferences, startQuick, openAdvanced, openClub, openAcademy, openTrials,
  openRooms, openCommunity, openCustomMatch }) {
  const root = document.getElementById("game-home");
  const pitch = root.querySelector("#home-pitch");
  const edition = root.querySelector("#home-edition");
  const exhibition = root.querySelector("#home-exhibition");
  const exhibitionScore = exhibition.querySelector("strong");
  const exhibitionClock = exhibition.querySelector("time");
  const play = root.querySelector("#quick-play");
  const playLabel = play.querySelector("strong");
  const roster = root.querySelector("#quick-roster");
  const duration = root.querySelector("#quick-duration");
  const help = root.querySelector("#home-controls");
  const settings = root.querySelector("#home-settings");
  const advanced = root.querySelector("#home-advanced");
  const brand = root.querySelector("#home-brand");
  const club = root.querySelector("#home-club");
  const academy = root.querySelector("#home-academy");
  const trials = root.querySelector("#home-trials");
  const customMatch = root.querySelector("#home-custom-match");
  const rooms = root.querySelector("#home-rooms");
  const community = root.querySelector("#home-community");
  const notice = root.querySelector("#home-notice");
  const hint = root.querySelector("#home-input-hint");
  const actionRows = [[club], [play], [customMatch], [academy, trials], [rooms, community], [help, settings, advanced]];
  const actions = actionRows.flat();
  const compact = matchMedia("(max-width: 640px), (max-aspect-ratio: 4/5)");
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  let config, arena, retryTimer, failures = 0, previewAttempt = false, view = 0, pending = false;

  for (const [control, open] of [[club, openClub], [academy, openAcademy], [trials, openTrials],
    [rooms, openRooms], [community, openCommunity], [customMatch, openCustomMatch]]) {
    if (typeof open !== "function") continue;
    control.hidden = false;
    control.addEventListener("click", () => open());
  }
  brand.hidden = !club.hidden;

  function clubProfile(profile) {
    const badge = club.querySelector(".home-club-badge");
    badge.innerHTML = clubCrest(profile?.badge);
    const name = club.querySelector("strong");
    const title = profile?.teamName || "我的俱乐部";
    const custom = title !== "我的俱乐部";
    name.textContent = title;
    club.querySelector("small").hidden = !custom;
    club.setAttribute("aria-label", custom ? `我的俱乐部：${title}` : title);
    for (const [property, color] of [["--kit-primary", profile?.primaryColor], ["--kit-secondary", profile?.secondaryColor]]) {
      if (typeof color === "string" && /^#[0-9a-f]{6}$/i.test(color)) club.style.setProperty(property, color);
      else club.style.removeProperty(property);
    }
  }
  clubProfile();

  function setInput(mode) {
    if (hint.dataset.input === mode) return;
    hint.dataset.input = mode;
    const divider = document.createElement("i");
    divider.setAttribute("aria-hidden", "true");
    hint.replaceChildren(...(mode === "pad" ? ["十字键 选择", divider, "A / × 确认"] : ["方向键 选择", divider, "Enter 确认"]));
    for (const action of actions) action.toggleAttribute("data-pad-focus", mode === "pad" && action === document.activeElement);
  }
  setInput("keyboard");

  function move(step, horizontal) {
    const rows = actionRows.map(row => row.filter(button => !button.disabled && !button.hidden)).filter(row => row.length);
    const active = document.activeElement;
    const current = rows.findIndex(row => row.includes(active));
    if (current < 0 && !play.disabled) {
      play.focus();
      return;
    }
    if (horizontal && current >= 0) {
      const row = rows[current];
      if (row.length > 1) row[(row.indexOf(active) + step + row.length) % row.length].focus();
      return;
    }
    const next = current < 0 ? (step < 0 ? rows.length - 1 : 0) : (current + step + rows.length) % rows.length;
    const column = current < 0 ? 0 : rows[current].indexOf(active);
    rows[next][Math.min(rows[next].length - 1, column)].focus();
  }
  root.addEventListener("focusin", event => {
    for (const action of actions) action.toggleAttribute("data-pad-focus", hint.dataset.input === "pad" && action === event.target);
  });
  root.addEventListener("pointerdown", () => setInput("keyboard"));
  document.addEventListener("keydown", event => {
    if (root.hidden || document.querySelector("dialog[open]") || event.defaultPrevented || event.altKey ||
        event.ctrlKey || event.metaKey) return;
    setInput("keyboard");
    const step = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1 }[event.key];
    if (step) {
      event.preventDefault();
      move(step, event.key === "ArrowLeft" || event.key === "ArrowRight");
    } else if (event.key === "Enter" && !root.contains(document.activeElement) && !play.disabled && !event.repeat) {
      event.preventDefault();
      play.click();
    }
  });

  function syncPlay() {
    const quick = config?.quick_game;
    play.disabled = !quick || pending;
    play.setAttribute("aria-busy", String(pending));
    playLabel.textContent = pending ? "准备比赛…" : config?.match_phase === "play" ? "继续比赛" : "快速比赛";
    if (!quick) return;
    const teams = Object.values(config.teams);
    roster.textContent = `${teams.filter(side => side === 1).length} 对 ${teams.filter(side => side === 2).length}`;
    const seconds = Math.ceil(quick.duration_s);
    const minutes = Math.floor(seconds / 60), remainder = seconds % 60;
    duration.textContent = minutes ? (remainder ? `${minutes} 分 ${remainder} 秒` : `${minutes} 分钟`) : `${seconds} 秒`;
  }

  play.addEventListener("click", async () => {
    if (play.disabled || root.hidden) return;
    pending = true;
    notice.textContent = "";
    syncPlay();
    stopPreview();
    try {
      await startQuick();
    } catch (error) {
      notice.textContent = error instanceof Error && error.message ? error.message : "比赛暂时无法开始，请重试。";
    } finally {
      pending = false;
      syncPlay();
      void preview();
      if (!root.hidden && !document.querySelector("dialog[open]") && document.activeElement === document.body) play.focus();
    }
  });
  help.addEventListener("click", () => document.getElementById("controls").showModal());
  advanced.addEventListener("click", openAdvanced);

  function applyPreferences() {
    if (!arena) return;
    Object.assign(arena.settings, preferences, {
      // The background needs fewer updates than the active playfield.
      fps: Math.min(preferences.fps, 30), standFocus: false, metrics: false, clubKit: null,
    });
    arena.configure();
  }

  function showPreview(frame) {
    const ready = Boolean(frame);
    if (exhibition.hidden === ready) {
      pitch.toggleAttribute("data-ready", ready);
      edition.hidden = ready;
      exhibition.hidden = !ready;
    }
    if (ready && Array.isArray(frame.score)) {
      const [blue, red] = frame.score;
      const score = `${blue} : ${red}`;
      if (exhibitionScore.textContent !== score) {
        exhibitionScore.textContent = score;
        exhibitionScore.setAttribute("aria-label", `蓝方 ${blue}，红方 ${red}`);
      }
    }
    if (ready && Number.isFinite(frame.clock)) {
      const seconds = Math.floor(frame.clock);
      const clock = `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
      if (exhibitionClock.textContent !== clock) exhibitionClock.textContent = clock;
    }
  }

  function stopPreview() {
    view++;
    clearTimeout(retryTimer);
    arena?.detach();
    arena = null;
    failures = 0;
    previewAttempt = false;
    showPreview(null);
  }

  function retryPreview(revision) {
    if (revision !== view) return;
    showPreview(null);
    if (++failures > 2) return;
    retryTimer = setTimeout(() => {
      previewAttempt = false;
      void preview();
    }, failures * 2500);
  }

  async function preview() {
    const description = config?.player_3d;
    if (root.hidden || document.hidden || pending || previewAttempt || !config?.quick_game ||
        description?.kind !== "three") return;
    previewAttempt = true;
    const revision = view;
    try {
      const { Arena } = await import("./arena.js");
      if (revision !== view) return;
      const start = performance.now();
      const aimCamera = () => {
        const now = performance.now();
        const reduced = preferences.reduced || reducedMotion.matches;
        const orbit = reduced ? 0 : (now - start) / 1000;
        const narrow = compact.matches;
        const { length } = description.field;
        scene.free.yaw = -.64 + .13 * Math.sin(orbit * .11);
        scene.free.pitch = (narrow ? .55 : .44) + .035 * Math.sin(orbit * .08);
        scene.free.distance = Math.max(narrow ? 11.5 : 10.6, length * .48);
        // Push the field center to the right so the actual game stays in view behind the menu.
        const camera = scene.camera;
        camera.filmOffset = narrow ? 0 :
          -.38 * camera.getFilmWidth() * Math.tan(camera.fov * Math.PI / 360) * camera.aspect;
      };
      const scene = arena = new Arena(pitch, null, () => {
        if (scene.status === "error") retryPreview(revision);
        else if (scene.status === "ready") {
          showPreview(scene.frame);
          aimCamera();
        }
      }, {});
      applyPreferences();
      const stream = scene.attach(null, null, description, null, {
        poseUrl: "/api/game/attract", startupMs: 30000,
      });
      scene.setCamera("free");
      aimCamera();
      await stream;
    } catch {
      // The menu stays usable when the renderer is unavailable.
      retryPreview(revision);
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stopPreview();
    else void preview();
  });

  return {
    update(value) {
      config = value;
      syncPlay();
      void preview();
    },
    show(value) {
      if (root.hidden === !value) return;
      root.hidden = !value;
      if (value) {
        syncPlay();
        void preview();
      } else {
        stopPreview();
        notice.textContent = "";
      }
    },
    club: clubProfile,
    configure: applyPreferences,
    poll(pad, menu) {
      if (root.hidden) return false;
      if (document.querySelector("dialog[open]")) {
        menu.poll(pad, false);
        return true;
      }
      const down = pad ? Array.from(pad.buttons, button => Boolean(button?.pressed)) : [];
      const active = pad && menu.index === pad.index && document.hasFocus() && !document.hidden;
      const pressed = button => active && down[button] && !menu.previous[button];
      const step = pressed(12) || pressed(14) ? -1 : pressed(13) || pressed(15) ? 1 : 0;
      const select = pressed(0), configure = pressed(9);
      menu.index = pad?.index;
      menu.previous = down;
      if (step || select || configure) setInput("pad");
      if (configure) settings.click();
      else if (step) move(step, pressed(14) || pressed(15));
      else if (select) (actions.includes(document.activeElement) ? document.activeElement : play).click();
      return true;
    },
  };
}
