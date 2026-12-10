"""Trusted-host adapter seams. Implementations never receive the runtime itself."""
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Protocol

from .records import ActionOffer, Candidate, CheckResult, JsonSnapshot, Observation, integer, text

# Monotonic instant by which the operation the runtime is dispatching must end.
# The runtime sets it from the run deadline; a trusted transport caps its own
# local wait with it. Adapters still never receive the runtime itself.
_dispatch_deadline: ContextVar[float | None] = ContextVar("grokcell_dispatch_deadline", default=None)


@contextmanager
def dispatch_window(seconds: float):
    token = _dispatch_deadline.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _dispatch_deadline.reset(token)


def dispatch_seconds_left() -> float | None:
    """Seconds left before the run deadline, or None outside a runtime dispatch."""
    deadline = _dispatch_deadline.get()
    return None if deadline is None else deadline - time.monotonic()


@dataclass(frozen=True, slots=True)
class Reply:
    value: str | bytes
    actual_microusd: int | None = 0
    metadata: JsonSnapshot | None = None
    # When actual_microusd is None (full charge unknown): the known part of the
    # charge, which the runtime never lets liability fall below.
    known_minimum_microusd: int | None = None

    def __post_init__(self):
        if type(self.value) not in (str, bytes):
            raise TypeError("adapter reply must be text or bytes")
        if self.metadata is not None and type(self.metadata) is not JsonSnapshot:
            raise TypeError("reply metadata must be an immutable snapshot")
        if self.actual_microusd is not None:
            integer(self.actual_microusd)
        if self.known_minimum_microusd is not None:
            integer(self.known_minimum_microusd)


class ObservedReplyError(ValueError):
    """Invalid provider content after billable usage was observed."""

    def __init__(self, message: str, actual_microusd: int | None,
                 metadata: JsonSnapshot, *, known_minimum_microusd: int | None = None):
        if actual_microusd is not None:
            integer(actual_microusd)
        if known_minimum_microusd is not None:
            integer(known_minimum_microusd)
        if type(metadata) is not JsonSnapshot:
            raise TypeError("observed provider metadata required")
        super().__init__(message)
        self.actual_microusd = actual_microusd
        # When the full charge is unknown: the part of it that is known (from
        # the valid usage totals). The runtime never lets liability fall below it.
        self.known_minimum_microusd = known_minimum_microusd
        self.metadata = metadata


class DecisionAdapter(Protocol):
    id: str
    mode: str

    def choose(self, observation: Observation, offers: tuple[ActionOffer, ...]) -> Reply: ...


class WorkerAdapter(Protocol):
    id: str
    mode: str

    def propose(self, request: JsonSnapshot) -> Reply: ...


@dataclass(frozen=True, slots=True)
class CheckContract:
    id: str
    checker_id: str
    environment_hash: str
    required: tuple[str, ...]

    def __post_init__(self):
        for value in (self.id, self.checker_id, self.environment_hash):
            text(value)
        object.__setattr__(self, "required", tuple(self.required))
        if not self.required or len(set(self.required)) != len(self.required):
            raise ValueError("nonempty unique mandatory checks required")
        for name in self.required:
            text(name)


class Verifier(Protocol):
    contract: CheckContract
    mode: str

    def verify(self, candidate: Candidate) -> tuple[CheckResult, ...]: ...
