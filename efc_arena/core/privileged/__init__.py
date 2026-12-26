"""Opt-in spectator-only facilities; never import from player-facing APIs."""

from .truth import TruthServer, capture_truth

__all__ = ["TruthServer", "capture_truth"]
