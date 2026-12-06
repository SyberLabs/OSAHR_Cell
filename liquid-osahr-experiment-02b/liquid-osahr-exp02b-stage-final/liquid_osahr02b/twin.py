"""02B reuses the 02A twin with 02B schema and model ids."""
from functools import partial

from liquid_osahr02a.twin import TwinConfig
from liquid_osahr02a.twin import build_model as _build_model

__all__ = ["TwinConfig", "build_model"]

build_model = partial(_build_model, experiment="02b")
