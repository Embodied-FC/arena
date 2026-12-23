import {createHeatModel} from "./model.js";
import {renderGrid} from "./renderer.js";

self.onmessage = ({data: {id, input, side, mode}}) => {
  const grid = renderGrid(createHeatModel(input, side), input.field, mode);
  self.postMessage({id, grid}, grid.pixels ? [grid.pixels.buffer] : []);
};
