// Menu buttons are edge-triggered even while the simulation is stopped.
export class MenuPad {
  previous = [];
  poll(pad, live) {
    const down = pad ? Array.from(pad.buttons, b => Boolean(b?.pressed)) : [];
    const edge = i => down[i] && !this.previous[i];
    const act = this.index === pad?.index && document.hasFocus() && !document.hidden;
    this.index = pad?.index;
    const buttons = act ? [0, 1, 2, 4, 8, 9, 12, 13, 14, 15].filter(edge) : [];
    this.previous = down;
    if (!buttons.length) return;
    const hit = i => buttons.includes(i);
    const $ = id => document.getElementById(id);
    const click = id => $(id)?.click();
    const modal = document.querySelector("dialog[open]");
    if (modal) {
      if (hit(1) || hit(9)) return modal.close();
      const active = document.activeElement;
      if (hit(0)) return active?.click();
      const step = hit(14) || hit(12) ? -1 : hit(15) || hit(13) ? 1 : 0;
      if (!step) return;
      if (active.type === "range" && (hit(14) || hit(15))) {
        active.stepUp(step);
        active.dispatchEvent(new Event("input"));
        return;
      }
      const list = [...modal.querySelectorAll("button,input")].filter(el => el.offsetWidth && !el.disabled);
      list[(list.indexOf(active) + list.length + step) % list.length]?.focus();
      return;
    }
    if (hit(9)) return document.querySelector(live ? "#match-header [data-settings]" : "#lobby [data-settings]").click();
    if (!live) {
      const choices = [...$("seat").querySelectorAll("input")];
      if (!choices.length || $("seat").disabled) return;
      const i = choices.findIndex(el => el.checked);
      const delta = hit(14) ? -1 : hit(15) ? 1 : hit(12) || hit(13) ? choices.length / 2 : 0;
      if (delta) choices[(i + choices.length + Math.floor(delta)) % choices.length].click();
      if (hit(2) && !$("takeover").hidden) click("force");
      if (hit(0)) click("claim");
      return;
    }
    if (hit(8)) click("release");
    else if (hit(1)) click("stop");
    else if (hit(2)) click("recover");
    else if (hit(4)) {
      const camera = $("camera");
      if (camera.hidden) click("follow");
      else {
        camera.selectedIndex = (camera.selectedIndex + 1) % camera.options.length;
        camera.dispatchEvent(new Event("change"));
      }
    }
  }
}

export function keyboardStick(enabled) {
  const keys = new Set();
  const pad = { index: -2, axes: [0, 0, 0, 0], buttons: [] };
  const clear = () => keys.clear();
  window.addEventListener("blur", clear);
  window.addEventListener("keydown", e => {
    if (!enabled() || e.target.matches("select,input") || !e.code.startsWith("Arrow")) return;
    e.preventDefault();
    if (!e.repeat) keys.add(e.code);
  });
  window.addEventListener("keyup", e => keys.delete(e.code));
  return { clear, read() {
    if (!enabled()) clear();
    if (!keys.size) return null;
    pad.axes[0] = +keys.has("ArrowRight") - +keys.has("ArrowLeft");
    pad.axes[1] = +keys.has("ArrowDown") - +keys.has("ArrowUp");
    return pad;
  } };
}
