import assert from "node:assert/strict";
import test from "node:test";
import { clubCrest, createClubStore } from "../club.js";
import { clubMatchSummary } from "../matchday.js";

const memoryStorage = () => {
  const values = new Map();
  return { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value) };
};

test("a locally saved kit survives reload and importing team details keeps the player's name", () => {
  const storage = memoryStorage(), club = createClubStore(storage);
  club.saveProfile({ teamName: "飞羽", playerName: "  Keeper ", badge: "star",
    primaryColor: "#D1bcce", secondaryColor: "#101010" });
  assert.deepEqual(createClubStore(storage).profile(), {
    teamName: "飞羽", playerName: "Keeper", badge: "star", primaryColor: "#d1bcce", secondaryColor: "#101010",
  });
  club.saveProfile({ teamName: "草原", badge: "__proto__", primaryColor: ["#aabbcc"], secondaryColor: "white" });
  assert.deepEqual(club.profile(), {
    teamName: "草原", playerName: "Keeper", badge: "shield", primaryColor: "#1460be", secondaryColor: "#d8ff72",
  });
  assert.equal(clubCrest("__proto__"), clubCrest("shield"));
});

test("finished results survive reload, and slow telemetry completes one match without counting it twice", () => {
  const storage = memoryStorage(), club = createClubStore(storage);
  const teams = { red_1: 2, blue_1: 1 };
  const obs = { generation: 3, match: { phase: "finished", score: [1, 2], clock_s: 180 } };
  assert.equal(clubMatchSummary({ ...obs, match: { phase: "play" } }, null, teams, "red_1", "serverA"), null);
  const stale = { phase: "finished", generation: 2, stats: { touches: { red_1: 99, blue_1: 99 } } };
  const initial = clubMatchSummary(obs, stale, teams, "red_1", "serverA");
  assert.equal(initial.touches, null);
  assert.equal(club.record(initial), true);
  const delayed = { phase: "finished", generation: 3, stats: { touches: { red_1: 0, blue_1: 11 } } };
  assert.equal(club.record(clubMatchSummary(obs, delayed, teams, "red_1", "serverA")), true);
  assert.equal(club.record(initial), true, "a repeated incomplete snapshot cannot erase telemetry");
  const reload = createClubStore(storage);
  const [match] = reload.history();
  assert.equal(reload.history().length, 1);
  assert.deepEqual(match.score, [1, 2]);
  assert.equal(match.side, 1);
  assert.equal(match.duration, 180);
  assert.equal(match.touches, 0);
  assert.deepEqual(match.teamTouches, [11, 0]);
  assert.equal(reload.record({ ...initial, score: [2, 1] }), false, "a different result with the same identity is rejected");
  assert.equal(reload.record(clubMatchSummary(obs, delayed, teams, "red_1", "serverB")), true);
  assert.equal(reload.history().length, 2, "generations can repeat after the service restarts");
});

test("a blocked storage adapter leaves a usable profile and result in the current page", () => {
  const blocked = () => { throw Error("storage denied"); };
  const club = createClubStore({ getItem: blocked, setItem: blocked });
  club.saveProfile({ teamName: "临时球队" });
  assert.equal(club.record({ id: "one", score: [0, 0], side: 0, duration: 180 }), true);
  assert.equal(club.profile().teamName, "临时球队");
  assert.equal(club.history().length, 1);
  assert.equal(club.sessionOnly, true);
});
