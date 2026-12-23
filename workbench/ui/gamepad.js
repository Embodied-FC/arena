const DEAD_ZONE = 0.18;
const TRIGGER_DEAD_ZONE = 0.06;
const LIMITS = { vx: [-1.5, 3], vy: [-1, 1], vtheta: [-2, 2] };
const HEAD_YAW = [-1.13, 1.13], HEAD_PITCH = [-0.34, 0.43];
const clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
const angleDelta = (a, b) => Math.atan2(Math.sin(a - b), Math.cos(a - b));
const pressed = (pad, index) => Boolean(pad.buttons[index]?.pressed);
const triggerHeld = (pad, index) => {
  const button = pad.buttons[index];
  return (button?.value ?? Number(Boolean(button?.pressed))) >= TRIGGER_DEAD_ZONE;
};

export function readStick(pad, offset = 0, deadzone = DEAD_ZONE, rotation = 0) {
  const x = pad.axes[offset] || 0, y = -(pad.axes[offset + 1] || 0);
  const length = Math.hypot(x, y);
  return length > deadzone
    ? { heading: Math.atan2(y, x) + rotation, power: (Math.min(1, length) - deadzone) / (1 - deadzone) }
    : { heading: null, power: 0 };
}

export class GamepadInput {
  constructor() { this.reset(); }

  reset() {
    this.armed = false;
    this.moveLocked = false;
    this.shotLocked = false;
    this.dribbleLocked = false;
    this.previous = {};
  }

  interrupt() {
    this.moveLocked = true;
    this.shotLocked = true;
    this.dribbleLocked = true;
  }

  sample(pad, { rotation = 0, deadzone = DEAD_ZONE, swap = false } = {}) {
    const left = readStick(pad, 0, deadzone, rotation), right = readStick(pad, 2, deadzone, rotation);
    // Give small movement inputs more travel while retaining the midpoint and
    // full speed. Keep the right stick linear: its power also controls shots.
    left.power = left.power * left.power * (3 - 2 * left.power);
    const head = { yaw: Number(pressed(pad, 14)) - Number(pressed(pad, 15)),
      pitch: Number(pressed(pad, 13)) - Number(pressed(pad, 12)) };
    const buttons = { pass: pressed(pad, 0), through: pressed(pad, 3), chase: pressed(pad, 5) };
    const rt = triggerHeld(pad, swap ? 6 : 7), lt = triggerHeld(pad, swap ? 7 : 6);
    if (!this.armed) {
      // Do not bring inputs held during entry, reconnect or a stoppage into play.
      this.armed = !left.power && !right.power && ![12, 13, 14, 15].some(i => pressed(pad, i)) &&
        !rt && !lt && !Object.values(buttons).some(Boolean);
      return null;
    }
    if (!left.power && !right.power && !head.yaw && !head.pitch) this.moveLocked = false;
    if (!rt) this.shotLocked = false;
    if (!lt) this.dribbleLocked = false;
    const shooting = rt && !this.shotLocked, dribbling = lt && !this.dribbleLocked;
    if (shooting || dribbling) this.moveLocked = false;
    const edge = name => buttons[name] && !this.previous[name];
    const action = !rt ? (edge("pass") ? "pass" : edge("through") ? "through" : edge("chase") ? "chase" : null) : null;
    this.previous = buttons;
    return { left, right, head, driving: !this.moveLocked, action, shooting, dribbling };
  }
}

export function dribbleParams(left, yaw) {
  return { heading_world: left.heading ?? yaw, speed: 2.5 * left.power, stop: !left.power };
}

export function walkParams(left, right, yaw, limits = {}) {
  const max = (axis, direction) => (limits[axis] || LIMITS[axis])[direction < 0 ? 0 : 1];
  let vx = 0, vy = 0, vtheta = 0;
  if (left.power) {
    const delta = angleDelta(left.heading, yaw);
    const x = Math.cos(delta), y = Math.sin(delta);
    // Intersect the desired direction with the signed velocity limits, then scale by stick travel.
    const speed = left.power * Math.min(
      x ? max("vx", x) / x : Infinity, y ? max("vy", y) / y : Infinity);
    vx = clamp(x * speed, ...(limits.vx || LIMITS.vx));
    vy = clamp(y * speed, ...(limits.vy || LIMITS.vy));
  }
  const facing = right.power ? right : left;
  if (facing.power) {
    const error = angleDelta(facing.heading, yaw);
    if (Math.abs(error) > 0.035) {
      vtheta = max("vtheta", error) * facing.power * Math.min(1, (Math.abs(error) - 0.035) / 0.7);
    }
  }
  return { vx: vx || 0, vy: vy || 0, vtheta };
}

export function moveHead(target, self, direction, seconds) {
  const yaw = target?.head_yaw ?? self.head_yaw ?? 0;
  const pitch = target?.head_pitch ?? self.head_pitch ?? 0;
  return {
    head_yaw: clamp(yaw + direction.yaw * seconds * 1.25, ...HEAD_YAW),
    head_pitch: clamp(pitch + direction.pitch * seconds * 0.72, ...HEAD_PITCH),
  };
}

export const shotSpeed = power => 1 + 8 * power;

export function kickTarget(action, stick, power, obs, ball, field, team, assist = true) {
  if (action === "shot") {
    const goalX = team === 2 ? -field.half_length : field.half_length;
    return { heading: stick.heading ?? Math.atan2(0 - ball.y, goalX - ball.x), speed: shotSpeed(power) };
  }
  const heading = stick.heading ?? obs.self.yaw;
  let best = null;
  for (const player of assist ? obs.players : []) {
    if (!player.visible || player.team_id !== team || player.seat === obs.seat) continue;
    const dx = player.x - ball.x, dy = player.y - ball.y, distance = Math.hypot(dx, dy);
    const angle = Math.abs(angleDelta(Math.atan2(dy, dx), heading));
    if (distance < 0.35 || angle > Math.PI / 3) continue;
    const score = angle + 0.055 * distance;
    if (!best || score < best.score) best = { player, score };
  }
  const through = action === "through";
  if (!best) return { heading, speed: through ? 4.5 : 2.8 };
  const lead = through ? 1.0 : 0;
  const tx = clamp(best.player.x + lead * Math.cos(heading), -field.half_length, field.half_length);
  const ty = clamp(best.player.y + lead * Math.sin(heading), -field.half_width, field.half_width);
  const range = Math.hypot(tx - ball.x, ty - ball.y);
  return {
    heading: Math.atan2(ty - ball.y, tx - ball.x),
    speed: through ? clamp(3.4 + 0.55 * range, 4, 6.5) : clamp(2 + 0.5 * range, 2.2, 4.2),
  };
}
