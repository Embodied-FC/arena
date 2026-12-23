import assert from "node:assert/strict";
import test from "node:test";
import { clubCard, matchSummary, roomSeatLink } from "../rooms.js";

test("two selectable room seats point to distinct Workbench claims; occupied and finished seats do not", () => {
  const room = {
    state: "waiting", url: "http://127.0.0.1:8092/?mode=match",
    seats: [{ seat: "blue 1", status: "open" }, { seat: "red_2", status: "ai" }, { seat: "red_1", status: "human" }],
  };
  const hub = "http://localhost:8080/";
  assert.equal(roomSeatLink(room, "blue 1", hub), "http://127.0.0.1:8092/?mode=match&seat=blue+1");
  assert.equal(roomSeatLink(room, "red_2", hub), "http://127.0.0.1:8092/?mode=match&seat=red_2");
  assert.equal(roomSeatLink(room, "red_1", hub), null);
  assert.equal(roomSeatLink({ ...room, state: "finished" }, "red_2", hub), null);
  assert.equal(roomSeatLink({ ...room, url: "https://other.test/" }, "red_2", hub), null);
});

test("community accepts only club branding and rejects injected badges and colors", () => {
  const shared = { name: " Touring FC ", crest: "shield", primary: "#ca9934", secondary: "#622B4E", playerName: "Friend" };
  assert.deepEqual(clubCard(shared), { name: "Touring FC", crest: "shield", primary: "#ca9934", secondary: "#622B4E" });
  for (const change of [{ name: " " }, { crest: "constructor" }, { crest: "<svg/>" }, { secondary: "url(bad.svg)" }])
    assert.equal(clubCard({ ...shared, ...change }), null);
});

test("room cards distinguish a preset from custom dimensions and describe the opening side", () => {
  assert.equal(matchSummary({ players_per_team: 11, pitch: "fifa" }), "11 对 11 · FIFA 105 × 68 米");
  assert.equal(matchSummary({ players_per_team: 2, duration_s: 180, opening_team: 1, pitch: "beijing2026" }),
    "2 对 2 · 3 分钟 · 蓝方开球 · 北京 2026 22 × 14 米");
  assert.equal(matchSummary({ players_per_team: 1, duration_s: 75, opening_team: 2, pitch: "custom", field_length: 18.5, field_width: 10 }),
    "1 对 1 · 75 秒 · 红方开球 · 自定义球场 18.5 × 10 米");
  assert.equal(matchSummary(undefined), "");
});
