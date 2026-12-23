"""Loader and Torch runtime for Booster motion EigenMLPHist binaries."""
from __future__ import annotations

import struct
from pathlib import Path
from typing import BinaryIO, Mapping

import numpy as np
import torch
import torch.nn.functional as F


LAYER_PREFIXES = ("actor.0", "actor.2", "actor.4", "actor.6")


def _read_exact(handle: BinaryIO, size: int, context: str) -> bytes:
    data = handle.read(size)
    if len(data) != size:
        raise ValueError(f"truncated Eigen policy while reading {context}")
    return data


def _read_int32(handle: BinaryIO, context: str) -> int:
    return int(struct.unpack("<i", _read_exact(handle, 4, context))[0])


def load_eigen_tensor_dict(path: Path) -> dict[str, np.ndarray]:
    tensors: dict[str, np.ndarray] = {}
    with path.open("rb") as handle:
        while True:
            first = handle.read(1)
            if not first:
                break
            name_size = struct.unpack("<i", first + _read_exact(handle, 3, "name length"))[0]
            if not 0 < name_size <= 4096:
                raise ValueError(f"invalid tensor name length {name_size} in {path}")
            name = _read_exact(handle, name_size, "tensor name").decode("utf-8")
            rows = _read_int32(handle, f"{name} rows")
            cols = _read_int32(handle, f"{name} columns")
            if rows <= 0 or cols <= 0 or rows * cols > 200_000_000:
                raise ValueError(f"invalid tensor shape ({rows}, {cols}) for {name!r}")
            values = _read_exact(handle, rows * cols * 8, f"{name} values")
            if name in tensors:
                raise ValueError(f"duplicate tensor {name!r} in {path}")
            tensors[name] = np.frombuffer(values, dtype="<f8").reshape(rows, cols).copy()
    if not tensors:
        raise ValueError(f"Eigen policy contains no tensors: {path}")
    return tensors


class EigenMLPHistPolicy(torch.nn.Module):
    def __init__(self, tensors: Mapping[str, np.ndarray], device: torch.device | str = "cpu") -> None:
        super().__init__()
        previous_size: int | None = None
        for index, prefix in enumerate(LAYER_PREFIXES):
            weight = np.asarray(tensors[f"{prefix}.weight"], dtype=np.float64)
            bias = np.asarray(tensors[f"{prefix}.bias"], dtype=np.float64).reshape(-1)
            if weight.ndim != 2 or bias.shape != (weight.shape[0],):
                raise ValueError(f"invalid Eigen layer {prefix} shapes: weight={weight.shape}, bias={bias.shape}")
            if previous_size is not None and weight.shape[1] != previous_size:
                raise ValueError(f"Eigen layer {prefix} input size does not match previous output")
            self.register_buffer(f"weight_{index}", torch.as_tensor(weight, dtype=torch.float64, device=device))
            self.register_buffer(f"bias_{index}", torch.as_tensor(bias, dtype=torch.float64, device=device))
            previous_size = int(weight.shape[0])
        self.input_size = int(self.weight_0.shape[1])
        self.output_size = int(self.weight_3.shape[0])

    @classmethod
    def from_file(cls, path: Path, device: torch.device | str = "cpu") -> "EigenMLPHistPolicy":
        return cls(load_eigen_tensor_dict(path), device)

    def forward(self, inputs: torch.Tensor) -> torch.Tensor:
        outputs = inputs.to(device=self.weight_0.device, dtype=torch.float64)
        if outputs.shape[-1] != self.input_size:
            raise ValueError(f"Eigen policy expects {self.input_size} inputs, got {outputs.shape[-1]}")
        outputs = F.elu(F.linear(outputs, self.weight_0, self.bias_0))
        outputs = F.elu(F.linear(outputs, self.weight_1, self.bias_1))
        outputs = F.elu(F.linear(outputs, self.weight_2, self.bias_2))
        return F.linear(outputs, self.weight_3, self.bias_3)

    def predict_numpy(self, inputs: np.ndarray) -> np.ndarray:
        with torch.inference_mode():
            return self(torch.as_tensor(inputs)).cpu().numpy()
