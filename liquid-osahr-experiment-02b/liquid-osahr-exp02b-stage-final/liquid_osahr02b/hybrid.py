"""02B runs the 02A hybrid runtime under its own runtime version tag."""
from liquid_osahr02a.hybrid import NEURAL_RULES
from liquid_osahr02a.hybrid import HybridLiquidRuntime as _HybridLiquidRuntime02A

__all__ = ["NEURAL_RULES", "HybridLiquidRuntime"]


class HybridLiquidRuntime(_HybridLiquidRuntime02A):
    RUNTIME_VERSION = "liquid-osahr-02b-0.1.0"
