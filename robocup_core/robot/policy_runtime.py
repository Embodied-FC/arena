from __future__ import annotations

from pathlib import Path

import numpy as np
import torch


def resolve_policy_device(requested: str | None) -> tuple[torch.device, str, str]:
    requested_name = "auto" if requested is None else str(requested).strip().lower()
    if requested_name in {"", "auto"}:
        resolved_name = "cuda" if torch.cuda.is_available() else "cpu"
        return torch.device(resolved_name), requested_name, resolved_name
    if requested_name in {"gpu", "cuda"}:
        requested_name = "cuda"
    if requested_name == "cpu":
        return torch.device("cpu"), requested_name, "cpu"
    if requested_name.startswith("cuda"):
        if not torch.cuda.is_available():
            raise RuntimeError("policy_device requests CUDA, but torch.cuda.is_available() is false")
        return torch.device(requested_name), requested_name, requested_name
    raise ValueError(f"unsupported policy_device={requested!r}; expected auto, cpu, cuda, or cuda:N")


def load_policy_module(path: Path, device: torch.device) -> torch.jit.ScriptModule:
    policy = torch.jit.load(str(path), map_location=device)
    policy.to(device)
    policy.eval()
    return policy


def _forward_input_count(policy: torch.jit.ScriptModule) -> int:
    try:
        return max(0, len(policy.forward.schema.arguments) - 1)
    except AttributeError:
        return 1


def run_policy(
    policy: torch.jit.ScriptModule,
    obs_history: np.ndarray,
    device: torch.device,
    aux_history: np.ndarray | None = None,
) -> np.ndarray:
    with torch.inference_mode():
        inputs = torch.from_numpy(obs_history).to(device=device).unsqueeze(0)
        if aux_history is not None and _forward_input_count(policy) >= 2:
            aux_inputs = torch.from_numpy(aux_history).to(device=device).unsqueeze(0)
            return policy(inputs, aux_inputs).squeeze(0).cpu().numpy()
        return policy(inputs).squeeze(0).cpu().numpy()


def run_policy_batch(policy: torch.jit.ScriptModule, obs_batch: np.ndarray, device: torch.device) -> np.ndarray:
    with torch.inference_mode():
        inputs = torch.from_numpy(obs_batch).to(device=device)
        outputs = policy(inputs).cpu().numpy()
        if outputs.ndim == 1:
            outputs = outputs[np.newaxis, :]
        return outputs
