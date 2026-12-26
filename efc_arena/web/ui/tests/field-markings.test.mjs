import assert from "node:assert/strict";
import test from "node:test";
import { cornerFlagPositions, fieldMarkings } from "../../field-markings.js";

test("custom pitch paint follows the supplied dimensions even without penalty arcs", () => {
  const paint = fieldMarkings({
    type: "custom", length: 30, width: 10, line_width: .09,
    penalty_area_length: 7, penalty_area_width: 6, goal_area_length: 3, goal_area_width: 4,
    circle_radius: 1.5, corner_arc_radius: .4, penalty_dist: 4.3, penalty_mark_size: .2,
  });
  assert.ok(paint.lines.some(line => line.join() === "-15,5,15,5"));
  assert.ok(paint.lines.some(line => line.join() === "8,-3,8,3"));
  assert.ok(paint.lines.some(line => line.join() === "-12,-2,-12,2"));
  assert.deepEqual(paint.spots, [[0, 0, .1], [-10.7, 0, .1], [10.7, 0, .1]]);
  assert.deepEqual(paint.arcs[0], [0, 0, 1.5, 0, 2 * Math.PI]);
  assert.deepEqual(paint.arcs.slice(1).map(([x, y, radius]) => [x, y, radius]),
    [[15, 5, .4], [15, -5, .4], [-15, 5, .4], [-15, -5, .4]]);
});

test("the penalty arcs meet the box edge on the side facing midfield", () => {
  const { arcs } = fieldMarkings({
    length: 105, width: 68, penalty_area_length: 16.5, penalty_area_width: 40.32,
    penalty_dist: 11, penalty_arc_radius: 9.15,
  });
  assert.equal(arcs.length, 2);
  for (const [x, , radius, start, end] of arcs) {
    for (const t of [start, end]) {
      assert.ok(Math.abs(Math.abs(x + radius * Math.cos(t)) - 36) < 1e-10);
    }
    assert.ok(Math.abs(x + radius * Math.cos((start + end) / 2)) < 36);
  }
});

test("flag placement respects explicit preset options and older FIFA replays", () => {
  const oldReplay = {type: "fifa_11v11", length: 105, width: 68};
  assert.equal(cornerFlagPositions(oldReplay).length, 4);
  assert.deepEqual(cornerFlagPositions({...oldReplay, corner_flags: false}), []);
  assert.deepEqual(cornerFlagPositions({type: "custom", length: 30, width: 10, corner_flags: true}),
    [[-15, -5], [-15, 5], [15, -5], [15, 5]]);
});
