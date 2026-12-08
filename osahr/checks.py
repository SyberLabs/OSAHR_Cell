"""Value predicates shared by the validators of untrusted runtime state."""

from __future__ import annotations

import math
from typing import TypeGuard


def finite_number(value: object) -> TypeGuard[int | float]:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def nonnegative_number(value: object) -> TypeGuard[int | float]:
    return finite_number(value) and value >= 0.0


def nonnegative_int(value: object, limit: int | None = None) -> TypeGuard[int]:
    return (
        not isinstance(value, bool)
        and isinstance(value, int)
        and value >= 0
        and (limit is None or value <= limit)
    )
