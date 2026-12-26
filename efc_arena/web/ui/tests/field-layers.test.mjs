import assert from "node:assert/strict";
import test from "node:test";
import {fieldLayerEntries, paintFieldLayers} from "../../layers/field-layers.js";

const field = {length:18, width:12};
const heatmap = values => ({type:"heatmap", value:{width:2, height:2, values}});
const vectors = values => ({type:"vector_field", value:{width:2, height:2, values}});

test("debug heatmaps span the pitch with row zero at the negative Y edge", () => {
  let pixels;
  const maps = [], stack = [];
  const raster = {
    getContext() {
      return {createImageData: (w, h) => ({data:new Uint8ClampedArray(w * h * 4)}),
        putImageData: image => { pixels = [...image.data]; }};
    },
  };
  const ctx = {
    canvas: {ownerDocument: {createElement() { return raster; }}},
    globalAlpha: 1,
    save() { stack.push(this.globalAlpha); },
    restore() { this.globalAlpha = stack.pop(); },
    setLineDash() {},
    drawImage(source, x, y, width, height) {
      assert.equal(source, raster);
      maps.push({alpha:this.globalAlpha, rect:[x,y,width,height], pixels});
    },
  };
  paintFieldLayers(ctx, field, [heatmap([8, 0, -4, 2]), heatmap([0, 5, 5, 0]), heatmap([0, 0, 0, 0])]);
  assert.equal(maps.length, 2);
  for (const {rect, alpha} of maps) {
    assert.deepEqual(rect, [-9, -6, 18, 12]);
    assert.equal(alpha, .38 / 2);
  }
  const frame = maps[0].pixels;
  assert.deepEqual([frame[3], frame[7], frame[11], frame[15]], [255, 0, 128, 64]);
  assert.notDeepEqual(frame.slice(0, 3), frame.slice(8, 11), "signed cells are distinguishable");
  assert.equal(ctx.globalAlpha, 1);
  paintFieldLayers(ctx, field, [heatmap([1]), heatmap([NaN, 0, 0, 0]), heatmap([-0, 0, 0, 0])]);
  paintFieldLayers(ctx, field, []);
  assert.equal(maps.length, 2);
});

function canvasRecorder() {
  let path;
  const strokes = [], labels = [], transforms = [];
  const ctx = {
    save() {}, restore() {}, setLineDash() {},
    beginPath() { path = []; },
    moveTo(x, y) { path.push([x, y]); },
    lineTo(x, y) { path.push([x, y]); },
    arc(x, y) { path.push([x, y]); },
    fill() {},
    stroke() { strokes.push(path); },
    translate(...d) { transforms.push(["translate", ...d]); },
    scale(...s) { transforms.push(["scale", ...s]); },
    strokeText() {},
    fillText(label, x, y) { labels.push({label, x, y, transforms:[...transforms]}); },
  };
  return {ctx, strokes, labels};
}

test("arrows, paths and vectors preserve field coordinates and displacements", () => {
  const {ctx, strokes} = canvasRecorder();
  paintFieldLayers(ctx, field, [
    {type:"arrow", value:[[-4, -1], [-2, 3]]},
    {type:"trajectory", value:[[1, -3], [3, 0], [5, 3]]},
    vectors([[1, 2], [-2, -1], [3, 0], [0, 0]]),
    {type:"trajectory", value:[[1, 2], ["3", 4]]},
    {type:"arrow", value:[[1, 2], [Infinity, 4]]},
    {type:"vector", value:[1, 2]},
    null,
  ]);
  assert.deepEqual(strokes.filter((path, i) => path.length > 1 && path !== strokes[i - 1]), [
    [[-4, -1], [-2, 3]],
    [[1, -3], [3, 0], [5, 3]],
    [[-4.5, -3], [-3.5, -1]],
    [[4.5, -3], [2.5, -4]],
    [[-4.5, 3], [-1.5, 3]],
  ]);
});

test("a marker is placed at its point, with only its label flipped upright", () => {
  const {ctx, strokes, labels} = canvasRecorder();
  paintFieldLayers(ctx, field, [
    {type:"marker", value:{point:[4, -3], label:"落点"}},
    {type:"marker", value:{point:[-2, 1]}},
    {type:"marker", value:{point:[2, 1], label:"bad\nlabel"}},
  ]);
  assert.deepEqual(strokes, [[[4, -3]], [[-2, 1]]]);
  assert.deepEqual(labels, [{label:"落点", x:0, y:-.23, transforms:[["translate",4,-3], ["scale",1,-1]]}]);
});

test("spatial channels enforce grid bounds, dense finite vectors, and UTF-8 marker labels", () => {
  const marker = label => ({type:"marker", value:{point:[0, 0], label}});
  const grid = (width, height) => ({type:"vector_field", value:{width,height,values:Array(width * height).fill([0, 0])}});
  const channels = {
    "team/vector_field": vectors([[-1000, 1000], [0, 1], [3, 4], [0, 0]]),
    "team/max_cells": grid(64, 4),
    "team/large_grid": grid(17, 16),
    "team/large_dimension": grid(65, 1),
    "team/long_vector": vectors([[1000.1, 0], [1, 2], [1, 2], [1, 2]]),
    "team/sparse_vector": vectors(Array(4)),
    "team/finite_vector": vectors([[1, NaN], [1, 2], [1, 2], [1, 2]]),
    "team/marker": marker("⚽".repeat(21) + "!"),
    "team/emoji": marker("🎯".repeat(16)),
    "team/oversized_label": marker("门".repeat(22)),
    "team/control_label": marker("a\u001fb"),
    "team/del_label": marker("a\u007fb"),
    "team/lone_surrogate": marker("\ud800"),
    "team/extra_marker_key": {type:"marker", value:{point:[1, 2], style:"red"}},
    "team/control_key\n": marker("ignored"),
    "team/legacy": heatmap([1, 2, 3, 4]),
    "team/description": {type:"text", value:"show only in the replay panel"},
  };
  assert.deepEqual(fieldLayerEntries(channels).map(entry => entry.key),
    ["team/emoji", "team/legacy", "team/marker", "team/max_cells", "team/vector_field"]);
});
