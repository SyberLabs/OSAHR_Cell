"""Validation and reconstruction of resumable runtime snapshots."""

from __future__ import annotations

import copy
import heapq
import math
from collections import deque
from collections.abc import Callable
from typing import Any

from .boundary import BoundaryDirection, BoundaryState, ExternalEvent, OutputEvent
from .canonical import stable_hash
from .checks import finite_number, nonnegative_int, nonnegative_number
from .errors import ReplayError, SchedulerError, ValidationError
from .graph import Hypergraph
from .meta import MetaRuleEvent
from .model import Model, RuntimeConfig
from .pattern import Rule, StateAssignment
from .pending_validation import valid_draw, validate_pending_event
from .runtime_state import RuntimeSnapshot, ScheduledAdaptation
from .schedulers import (
    NextReactionChannel,
    NextReactionSnapshot,
    SchedulerKind,
    ThinningAudit,
)

_STATE_ERRORS: tuple[type[Exception], ...] = (KeyError, TypeError, ValueError, ValidationError)
_INTEGRITY_ERRORS: tuple[type[Exception], ...] = (AttributeError, KeyError, TypeError, ValueError)


def _guarded(message: str, check: Callable[[], None], errors: tuple[type[Exception], ...] = _STATE_ERRORS) -> None:
    """Run ``check``; ReplayErrors pass through, the listed errors become ``message``."""
    try:
        check()
    except ReplayError:
        raise
    except errors as exc:
        raise ReplayError(message) from exc


def restore_runtime(
    runtime_type: type[Any],
    model: Model,
    snapshot: RuntimeSnapshot,
    *,
    config: RuntimeConfig | None = None,
) -> Any:
    config = _check_header(model, snapshot, config)
    identity_version = getattr(snapshot, "identity_version", None)
    if not nonnegative_int(identity_version) or identity_version not in {1, 2}:
        raise ReplayError("Snapshot run identity version is invalid")
    runtime = runtime_type(model, root_seed=snapshot.root_seed, config=config)
    _check_identity(runtime.run_id, snapshot.run_id, identity_version)
    recent_event_times = _check_recent_event_times(snapshot, config)
    _check_authoritative_state(runtime, model, snapshot)
    _check_queues(snapshot)
    _check_rng_and_outputs(snapshot)
    _check_scheduler_state(snapshot)
    _guarded("Snapshot integrity check failed", lambda: _check_integrity(snapshot), _INTEGRITY_ERRORS)

    _assign_state(runtime, snapshot)
    runtime._identity_version = identity_version
    runtime._recent_event_times = deque(recent_event_times)
    runtime._validate_scheduler_contract()
    runtime._validate_limits()
    if runtime.pending_internal is not None:
        runtime.pending_internal = validate_pending_event(runtime, runtime.pending_internal)
        runtime._pending_integrity = runtime.pending_internal.integrity_hash
    runtime._next_reaction_initialized = snapshot.next_reaction_initialized
    if snapshot.next_reaction_snapshot is not None:
        _restore_next_reaction(runtime, snapshot.next_reaction_snapshot)
    runtime.occurrence_index.clear()
    runtime._indexed_augmented_hash = None
    return runtime


def _check_header(model: Model, snapshot: RuntimeSnapshot, config: RuntimeConfig | None) -> RuntimeConfig:
    if not isinstance(snapshot, RuntimeSnapshot):
        raise ReplayError("Checkpoint does not contain a RuntimeSnapshot")
    format_version = getattr(snapshot, "format_version", None)
    if format_version != 2:
        raise ReplayError(f"Unsupported snapshot format version {format_version!r}")
    if snapshot.model_hash != model.hash:
        raise ReplayError("Snapshot model hash differs from the requested model")
    if not isinstance(snapshot.config, RuntimeConfig):
        raise ReplayError("Snapshot RuntimeConfig is invalid")
    _guarded("Snapshot RuntimeConfig is invalid", snapshot.config.__post_init__, (TypeError, ValueError))
    if config is not None and config != snapshot.config:
        raise ReplayError("Snapshot RuntimeConfig differs from the requested RuntimeConfig")
    config = snapshot.config
    if not isinstance(snapshot.scheduler_kind, SchedulerKind) or config.scheduler_kind is not snapshot.scheduler_kind:
        raise ReplayError("Snapshot scheduler and RuntimeConfig are inconsistent")
    if not (
        nonnegative_number(snapshot.time)
        and nonnegative_number(snapshot.last_event_time)
        and snapshot.last_event_time <= snapshot.time
    ):
        raise ReplayError("Snapshot time state is invalid")
    if not nonnegative_int(snapshot.event_index, config.max_events):
        raise ReplayError("Snapshot event index is invalid")
    if not nonnegative_int(snapshot.root_seed, (1 << 128) - 1):
        raise ReplayError("Snapshot root seed is invalid")
    if not isinstance(snapshot.continuation_allowed, bool):
        raise ReplayError("Snapshot continuation flag is invalid")
    return config


def _check_identity(run_id: str, snapshot_run_id: object, identity_version: int) -> None:
    if identity_version == 2 and run_id != snapshot_run_id:
        raise ReplayError("Snapshot run identity does not match the requested model/config")
    legacy_ok = (
        isinstance(snapshot_run_id, str)
        and len(snapshot_run_id) == 64
        and all(character in "0123456789abcdef" for character in snapshot_run_id)
    )
    if identity_version == 1 and not legacy_ok:
        raise ReplayError("Legacy snapshot run identity is invalid")


def _check_recent_event_times(snapshot: RuntimeSnapshot, config: RuntimeConfig) -> tuple[float, ...]:
    if not isinstance(snapshot.recent_event_times, tuple):
        raise ReplayError("Snapshot recent event times are invalid")
    times = tuple(snapshot.recent_event_times)
    in_range = all(nonnegative_number(value) and value <= snapshot.last_event_time for value in times)
    if not in_range or any(right < left for left, right in zip(times, times[1:], strict=False)):
        raise ReplayError("Snapshot recent event times are invalid")
    if len(times) > snapshot.event_index or len(times) > config.max_events_per_time_window:
        raise ReplayError("Snapshot recent event history exceeds configured limits")
    return times


def _check_authoritative_state(runtime: Any, model: Model, snapshot: RuntimeSnapshot) -> None:
    if not isinstance(snapshot.graph, Hypergraph):
        raise ReplayError("Snapshot graph is invalid")
    if snapshot.graph.schema.hash != model.graph.schema.hash:
        raise ReplayError("Snapshot graph schema differs from the requested model")
    if not isinstance(snapshot.boundary, BoundaryState):
        raise ReplayError("Snapshot boundary is invalid")
    if not isinstance(snapshot.rules, dict) or not all(
        isinstance(rule_id, str) and isinstance(rule, Rule) and rule_id == rule.rule_id
        for rule_id, rule in snapshot.rules.items()
    ):
        raise ReplayError("Snapshot rule map is invalid")
    if not isinstance(snapshot.parameters, dict) or not isinstance(snapshot.memory, dict):
        raise ReplayError("Snapshot adaptive state is invalid")

    def check() -> None:
        graph = snapshot.graph
        if stable_hash(graph.schema.to_canonical()) != graph.schema.hash:
            raise ReplayError("Snapshot graph schema hash is invalid")
        graph.validate()
        snapshot.boundary.validate(set(graph.vertices))
        for handle in snapshot.boundary.handles.values():
            if handle.binding is None:
                continue
            vertex_type = graph.vertices[handle.binding].type_id
            if not graph.schema.is_vertex_compatible(vertex_type, handle.interface_type):
                raise ReplayError(f"Snapshot boundary {handle.handle_id!r} has an incompatible binding")
        for rule in snapshot.rules.values():
            if stable_hash(rule.to_canonical()) != rule.hash:
                raise ReplayError(f"Snapshot rule {rule.rule_id!r} hash is invalid")
        stable_hash(snapshot.parameters)
        stable_hash(snapshot.memory)
        runtime.adaptive_registry.validate(snapshot.parameters)

    _guarded("Snapshot authoritative state is invalid", check)


def _check_queues(snapshot: RuntimeSnapshot) -> None:
    queue_specs: tuple[tuple[object, type[Any], str], ...] = (
        (snapshot.external_queue, ExternalEvent, "external"),
        (snapshot.adaptation_queue, ScheduledAdaptation, "adaptation"),
        (snapshot.meta_queue, MetaRuleEvent, "meta-rule"),
    )
    for queue, expected_type, label in queue_specs:
        if not isinstance(queue, list) or not all(
            isinstance(item, expected_type)
            and finite_number(item.simulation_time)
            and item.simulation_time >= snapshot.time
            for item in queue
        ):
            raise ReplayError(f"Snapshot {label} queue is invalid")

    def check() -> None:
        for event in snapshot.external_queue:
            handle = snapshot.boundary.handles[event.handle_id]
            if handle.direction not in {BoundaryDirection.INPUT, BoundaryDirection.BIDIRECTIONAL}:
                raise ReplayError(f"Snapshot input handle {event.handle_id!r} rejects input")
            handle.validate_payload(event.payload)
        for update in snapshot.adaptation_queue:
            if not isinstance(update.assignments, tuple) or not all(
                isinstance(assignment, StateAssignment) for assignment in update.assignments
            ):
                raise ReplayError("Snapshot adaptation assignments are invalid")
        for meta_event in snapshot.meta_queue:
            stable_hash(meta_event.bindings)

    _guarded("Snapshot queued state is invalid", check)


def _valid_rng_state(domain: object, state: object) -> bool:
    return (
        isinstance(domain, str)
        and isinstance(state, tuple)
        and len(state) == 4
        and any(state)
        and all(nonnegative_int(word, (1 << 64) - 1) for word in state)
    )


def _valid_output_event(event: object, snapshot: RuntimeSnapshot) -> bool:
    return (
        isinstance(event, OutputEvent)
        and nonnegative_number(event.simulation_time)
        and event.simulation_time <= snapshot.time
        and nonnegative_int(event.event_index, snapshot.event_index)
    )


def _check_rng_and_outputs(snapshot: RuntimeSnapshot) -> None:
    if not isinstance(snapshot.rng_states, dict) or not all(
        _valid_rng_state(domain, state) for domain, state in snapshot.rng_states.items()
    ):
        raise ReplayError("Snapshot random-stream state is invalid")
    if not isinstance(snapshot.output_events, list) or not all(
        _valid_output_event(event, snapshot) for event in snapshot.output_events
    ):
        raise ReplayError("Snapshot output events are invalid")

    def check() -> None:
        for event in snapshot.output_events:
            stable_hash(event.payload)

    _guarded("Snapshot output payload is invalid", check, (TypeError, ValueError))


def _valid_thinning_audit(audit: ThinningAudit, last_event_time: float) -> bool:
    cursor = audit.cursor_time
    return (
        isinstance(audit.draws, list)
        and all(valid_draw(draw) for draw in audit.draws)
        and nonnegative_int(audit.rejected_candidates)
        and nonnegative_int(audit.windows_crossed)
        and nonnegative_number(audit.integrated_activity)
        and isinstance(audit.integral_exact, bool)
        and (cursor is None or (finite_number(cursor) and cursor >= last_event_time))
    )


def _check_scheduler_state(snapshot: RuntimeSnapshot) -> None:
    initialized = snapshot.next_reaction_initialized
    if not isinstance(initialized, bool) or initialized != (snapshot.next_reaction_snapshot is not None):
        raise ReplayError("Snapshot next-reaction state is inconsistent")
    if snapshot.scheduler_kind is not SchedulerKind.NEXT_REACTION and initialized:
        raise ReplayError("Snapshot next-reaction state uses the wrong scheduler")
    nr_snapshot = snapshot.next_reaction_snapshot
    if nr_snapshot is not None:
        if not isinstance(nr_snapshot, NextReactionSnapshot):
            raise ReplayError("Snapshot next-reaction state is invalid")
        if not all(valid_draw(draw) for draw in nr_snapshot.audit_draws):
            raise ReplayError("Snapshot next-reaction audit draws are invalid")
    audit = snapshot.thinning_audit
    if not isinstance(audit, ThinningAudit) or not _valid_thinning_audit(audit, snapshot.last_event_time):
        raise ReplayError("Snapshot thinning audit is invalid")


def _check_integrity(snapshot: RuntimeSnapshot) -> None:
    if not isinstance(snapshot.integrity_hash, str) or snapshot.integrity_hash != snapshot.calculate_integrity_hash():
        raise ReplayError("Snapshot integrity check failed")


def _assign_state(runtime: Any, snapshot: RuntimeSnapshot) -> None:
    runtime.graph = snapshot.graph.clone()
    runtime.boundary = snapshot.boundary.clone()
    for name in ("rules", "parameters", "memory", "pending_internal", "output_events", "thinning_audit"):
        setattr(runtime, name, copy.deepcopy(getattr(snapshot, name)))
    for name in ("external_queue", "adaptation_queue", "meta_queue"):
        queue = copy.deepcopy(getattr(snapshot, name))
        heapq.heapify(queue)
        setattr(runtime, name, queue)
    runtime.time = snapshot.time
    runtime.last_event_time = snapshot.last_event_time
    runtime.event_index = snapshot.event_index
    runtime.random.restore(snapshot.rng_states)
    runtime.run_id = snapshot.run_id
    runtime.event_log = []
    runtime._continuation_allowed = snapshot.continuation_allowed
    runtime.occurrence_index.clear()
    runtime._indexed_augmented_hash = None


def _channel_consistent(channel: NextReactionChannel, hazard: float, now: float) -> bool:
    remaining = max(0.0, channel.threshold - channel.internal_time)
    planned_time = math.inf if channel.hazard <= 0.0 else channel.last_update_time + remaining / channel.hazard
    return (
        channel.hazard == hazard
        and channel.last_update_time <= now
        and channel.internal_time <= channel.threshold
        and channel.planned_time == planned_time
        and not (math.isfinite(channel.planned_time) and channel.planned_time < now)
    )


def _restore_next_reaction(runtime: Any, nr_snapshot: NextReactionSnapshot) -> None:
    try:
        runtime.next_reaction.restore(nr_snapshot)
    except (TypeError, ValueError, SchedulerError) as exc:
        raise ReplayError("Snapshot next-reaction state is invalid") from exc
    try:
        runtime._refresh_occurrences(force=True)
    except Exception as exc:
        raise ReplayError("Snapshot next-reaction occurrences are invalid") from exc
    occurrences = runtime.occurrence_index.occurrences
    if set(runtime.next_reaction.channels) != set(occurrences):
        raise ReplayError("Snapshot next-reaction channels are incomplete")
    for key, channel in runtime.next_reaction.channels.items():
        if not _channel_consistent(channel, occurrences[key].hazard, runtime.time):
            raise ReplayError("Snapshot next-reaction channel is invalid")
