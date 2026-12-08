"""Independent validation of authoritative runtime and pending scheduler state."""

from __future__ import annotations

import copy
import math
from typing import Any

from .canonical import stable_hash
from .checks import finite_number, nonnegative_number
from .errors import ReplayError
from .matcher import Match
from .pattern import Rule
from .rng import RandomDraw
from .runtime_state import EnabledOccurrence, PendingInternalEvent
from .schedulers import SchedulerKind


def valid_draw(draw: object) -> bool:
    return (
        isinstance(draw, RandomDraw)
        and isinstance(draw.domain, str)
        and isinstance(draw.purpose, str)
        and not isinstance(draw.raw_uint64, bool)
        and isinstance(draw.raw_uint64, int)
        and 0 <= draw.raw_uint64 < 1 << 64
        and isinstance(draw.uniform, float)
        and math.isfinite(draw.uniform)
        and 0.0 < draw.uniform < 1.0
        and draw.uniform == ((draw.raw_uint64 >> 11) + 0.5) / float(1 << 53)
        and isinstance(draw.discarded, bool)
    )


def _check_integrity(pending: PendingInternalEvent, expected_integrity: str | None) -> None:
    if expected_integrity is not None and pending.integrity_hash != expected_integrity:
        raise ReplayError("Pending internal event changed after planning")
    try:
        if pending.integrity_hash != pending.calculate_integrity_hash():
            raise ReplayError("Pending internal event integrity check failed")
    except ReplayError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ReplayError("Pending internal event integrity check failed") from exc


def _well_formed(runtime: Any, pending: PendingInternalEvent) -> bool:
    occurrence = pending.occurrence
    return (
        isinstance(occurrence, EnabledOccurrence)
        and isinstance(occurrence.rule, Rule)
        and isinstance(occurrence.match, Match)
        and isinstance(pending.draws, list)
        and all(valid_draw(draw) for draw in pending.draws)
        and finite_number(pending.absolute_time)
        and pending.absolute_time >= runtime.time
        and nonnegative_number(pending.planned_at_time)
        and pending.planned_at_time <= runtime.time
        and finite_number(pending.total_activity)
        and 0.0 < pending.total_activity <= runtime.config.max_total_activity
        and finite_number(occurrence.hazard)
        and 0.0 < occurrence.hazard <= pending.total_activity
        and isinstance(pending.planned_state_hash, str)
        and bool(pending.planned_state_hash)
        and isinstance(pending.scheduler_kind, SchedulerKind)
        and pending.scheduler_kind is runtime.scheduler_kind
        and isinstance(pending.survival_integral_exact, bool)
        and (pending.survival_integral is None or nonnegative_number(pending.survival_integral))
    )


def _authoritative(runtime: Any, pending: PendingInternalEvent) -> tuple[Rule, Match]:
    claimed = pending.occurrence.rule
    rule = runtime.rules.get(claimed.rule_id)
    if (
        rule is None
        or stable_hash(rule.to_canonical()) != rule.hash
        or stable_hash(claimed.to_canonical()) != claimed.hash
        or rule.hash != claimed.hash
    ):
        raise ReplayError("Pending rule is not authoritative")
    match = runtime.matcher.authoritative_rule_match(
        runtime.graph,
        rule,
        pending.occurrence.match,
        parameters=runtime.parameters,
        memory=runtime.memory,
        time=pending.planned_at_time,
    )
    if match is None:
        raise ReplayError("Pending match is not authoritative")
    if pending.planned_state_hash != runtime._state_hash_at(pending.planned_at_time):
        raise ReplayError("Pending proposal state has changed since planning")
    try:
        # Planning already populated this cache.  Rebuild only after restore or
        # rollback cleared it; do not defeat the incremental matcher per event.
        runtime._ensure_occurrences()
    except Exception as exc:
        raise ReplayError("Pending occurrence set is invalid") from exc
    enabled = {(key.rule_id, key.match_id) for key in runtime.occurrence_index.occurrences}
    if (rule.rule_id, match.match_id) not in enabled:
        raise ReplayError("Pending occurrence is not enabled")
    return rule, match


_DIRECT_SSA_DRAWS = (
    ("waiting_time", "direct_ssa_wait"),
    ("event_selection", "direct_ssa_rule"),
    ("event_selection", "direct_ssa_match"),
)


def _check_direct_ssa(runtime: Any, pending: PendingInternalEvent, key: tuple[str, str]) -> None:
    if (
        tuple((draw.domain, draw.purpose) for draw in pending.draws) != _DIRECT_SSA_DRAWS
        or any(draw.discarded for draw in pending.draws)
        or pending.survival_integral_exact is not True
        or pending.survival_integral is not None
    ):
        raise ReplayError("Pending direct-SSA scheduler state is invalid")
    index = runtime.occurrence_index
    selected = index.select(pending.draws[1].uniform, pending.draws[2].uniform)
    expected_time = pending.planned_at_time - math.log(pending.draws[0].uniform) / index.total_activity
    if (
        pending.total_activity != index.total_activity
        or pending.absolute_time != expected_time
        or key != (selected.rule.rule_id, selected.match.match_id)
        or pending.occurrence.hazard != selected.hazard
    ):
        raise ReplayError("Pending direct-SSA proposal provenance is invalid")


def _check_thinning(runtime: Any, pending: PendingInternalEvent, key: tuple[str, str]) -> None:
    if pending.survival_integral_exact != (pending.survival_integral is not None):
        raise ReplayError("Pending thinning integral state is inconsistent")
    index = runtime.occurrence_index
    state = {"graph": runtime.graph, "parameters": runtime.parameters, "memory": runtime.memory}
    hazards = index.hazards_at(**state, time=pending.absolute_time)
    selection_draws = [
        draw
        for draw in pending.draws
        if (draw.domain, draw.purpose) == ("thinning_selection", "accepted_occurrence") and not draw.discarded
    ]
    if len(selection_draws) != 1:
        raise ReplayError("Pending thinning selection draw is invalid")
    selected = index.select_from_hazards(hazards, selection_draws[0].uniform)
    if (
        runtime.thinning_audit.cursor_time != pending.absolute_time
        or pending.total_activity != math.fsum(hazards.values())
        or key != (selected.rule.rule_id, selected.match.match_id)
        or pending.occurrence.hazard != selected.hazard
    ):
        raise ReplayError("Pending thinning proposal provenance is invalid")
    if not pending.survival_integral_exact:
        return
    survival = index.integrated_activity(
        **state, start_time=runtime.last_event_time, end_time=pending.absolute_time
    )
    if survival is None or survival != pending.survival_integral:
        raise ReplayError("Pending thinning survival integral is invalid")


def _check_next_reaction(runtime: Any, pending: PendingInternalEvent, key: tuple[str, str]) -> None:
    if (
        pending.draws
        or pending.survival_integral_exact is not True
        or pending.survival_integral is not None
        or pending.planned_at_time != runtime.time
        or not runtime._next_reaction_initialized
    ):
        raise ReplayError("Pending next-reaction scheduler state is invalid")
    proposal = runtime.next_reaction.peek()
    if proposal is None:
        raise ReplayError("Pending next-reaction proposal is missing")
    selected_time, selected_key = proposal
    selected = runtime.occurrence_index.occurrences.get(selected_key)
    if (
        selected is None
        or selected_time != pending.absolute_time
        or key != (selected_key.rule_id, selected_key.match_id)
        or pending.total_activity != runtime.occurrence_index.total_activity
        or pending.occurrence.hazard != selected.hazard
    ):
        raise ReplayError("Pending next-reaction proposal provenance is invalid")


_PROVENANCE_CHECKS = {
    SchedulerKind.DIRECT_SSA: _check_direct_ssa,
    SchedulerKind.THINNING: _check_thinning,
    SchedulerKind.NEXT_REACTION: _check_next_reaction,
}


def validate_pending_event(
    runtime: Any,
    pending: object,
    *,
    expected_integrity: str | None = None,
) -> PendingInternalEvent:
    """Re-derive a pending proposal from authoritative state before it is used."""
    if not isinstance(pending, PendingInternalEvent):
        raise ReplayError("Pending internal event has an invalid type")
    _check_integrity(pending, expected_integrity)
    if not _well_formed(runtime, pending):
        raise ReplayError("Pending internal event state is invalid")
    rule, match = _authoritative(runtime, pending)
    _PROVENANCE_CHECKS[pending.scheduler_kind](runtime, pending, (rule.rule_id, match.match_id))
    return PendingInternalEvent(
        absolute_time=pending.absolute_time,
        occurrence=EnabledOccurrence(copy.deepcopy(rule), copy.deepcopy(match), pending.occurrence.hazard),
        draws=copy.deepcopy(pending.draws),
        planned_at_time=pending.planned_at_time,
        planned_state_hash=pending.planned_state_hash,
        total_activity=pending.total_activity,
        scheduler_kind=pending.scheduler_kind,
        survival_integral_exact=pending.survival_integral_exact,
        survival_integral=pending.survival_integral,
    )
