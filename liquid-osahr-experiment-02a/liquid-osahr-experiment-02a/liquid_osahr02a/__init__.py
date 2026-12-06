"""Liquid-OSAHR Experiment 02A.

A research implementation of topology-coupled continuous neural state driving
certifiably bounded stochastic graph-rewrite hazards in OSAHR.
"""

from __future__ import annotations

import sys
from pathlib import Path

_here = Path(__file__).resolve().parent
_root = next(p for p in _here.parents if (p / "osahr" / "__init__.py").exists())
# The kernel, then the earlier experiments whose code this one reuses.
for _path in (_root, _root / "liquid-osahr-experiment-01"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

__version__ = "0.1.0"

from .field import (
    Scenario,
    HazardBounds,
    AnchoredGraphCfC,
    AnchoredGraphGRU,
    OracleField,
    NeuralLiquidField,
    FrozenOpenLoopNeuralField,
)
from .hybrid import HybridLiquidRuntime

__all__ = [
    "Scenario",
    "HazardBounds",
    "AnchoredGraphCfC",
    "AnchoredGraphGRU",
    "OracleField",
    "NeuralLiquidField",
    "FrozenOpenLoopNeuralField",
    "HybridLiquidRuntime",
]
