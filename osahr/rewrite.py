"""Atomic DPO rewrite transactions."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from collections.abc import Mapping
from typing import Any, assert_never

from .boundary import BoundaryDelta, BoundaryDirection, BoundaryHandle, BoundaryState, OutputEvent
from .canonical import canonical_equal, stable_hash, validate_state_value
from .errors import MatchError, RewriteError
from .expr import evaluate_value, set_path
from .graph import GraphDelta, Hypergraph
from .ids import EntityId
from .matcher import Match, Matcher, build_expression_context
from .pattern import BoundaryEffectKind, Rule


@dataclass(slots=True)
class RewriteResult:
    graph: Hypergraph
    boundary: BoundaryState
    parameters: dict[str, Any]
    memory: dict[str, Any]
    graph_delta: GraphDelta
    boundary_delta: BoundaryDelta
    parameter_before: dict[str, Any]
    parameter_after: dict[str, Any]
    memory_before: dict[str, Any]
    memory_after: dict[str, Any]
    outputs: list[OutputEvent]
    post_vertex_map: dict[str, Any]
    post_edge_map: dict[str, Any]


class RewriteEngine:
    def __init__(self) -> None:
        self._matcher = Matcher()

    def is_applicable(
        self,
        *,
        graph: Hypergraph,
        boundary: BoundaryState,
        rule: Rule,
        match: Match,
    ) -> bool:
        """Return whether the structural DPO/boundary gluing conditions hold.

        This predicate is intentionally side-effect free and is used by stochastic
        schedulers *before* hazards enter the enabled activity. A match that cannot
        produce a valid DPO direct derivation is not a stochastic transition channel.
        """
        if match.rule_id != rule.rule_id or match.graph_epoch != graph.epoch:
            return False
        if any(entity_id not in graph.vertices for entity_id in match.vertex_map.values()):
            return False
        if any(entity_id not in graph.edges for entity_id in match.edge_map.values()):
            return False
        deleted_vertex_ids = {match.vertex_map[key] for key in rule.deleted_vertex_keys}
        deleted_edge_ids = {match.edge_map[key] for key in rule.deleted_edge_keys}
        for vertex_id in deleted_vertex_ids:
            if graph.incident_edges(vertex_id) - deleted_edge_ids:
                return False
        effected_handles = {effect.handle_id for effect in rule.boundary_effects}
        for handle_id, handle in boundary.handles.items():
            if handle.binding in deleted_vertex_ids and handle_id not in effected_handles:
                return False
        return True

    def apply(
        self,
        *,
        graph: Hypergraph,
        boundary: BoundaryState,
        parameters: dict[str, Any],
        memory: dict[str, Any],
        rule: Rule,
        match: Match,
        time: float,
        delta_time: float,
        event_index: int,
        event_id: str,
    ) -> RewriteResult:
        authoritative_match = self._matcher.authoritative_rule_match(
            graph,
            rule,
            match,
            parameters=parameters,
            memory=memory,
            time=time,
        )
        if authoritative_match is None:
            raise MatchError("Match is not valid for the authoritative graph and rule")
        match = authoritative_match
        if not self.is_applicable(
            graph=graph, boundary=boundary, rule=rule, match=match
        ):
            raise RewriteError("DPO dangling or boundary gluing condition failed")

        work_graph = graph.clone()
        work_boundary = boundary.clone()
        work_parameters = copy.deepcopy(parameters)
        work_memory = copy.deepcopy(memory)
        delta = GraphDelta()
        pre_context = build_expression_context(
            graph,
            match,
            parameters=parameters,
            memory=memory,
            time=time,
            delta_time=delta_time,
            extra={"meta": rule.meta},
        )
        post_vertex_map, post_edge_map = _rewrite_graph(work_graph, rule, match, pre_context, delta)
        boundary_delta = _apply_boundary_effects(work_boundary, rule, post_vertex_map)
        work_graph.validate()
        work_boundary.validate(set(work_graph.vertices))
        _check_boundary_types(work_graph, work_boundary)

        # Post-state context used for adaptation and outputs.
        post_match = Match.create(
            rule_id=rule.rule_id,
            vertex_map=post_vertex_map,
            edge_map=post_edge_map,
            bindings=match.bindings,
            graph_epoch=work_graph.epoch,
        )
        extra = {"pre": pre_context, "meta": rule.meta}
        post_context = build_expression_context(
            work_graph, post_match, parameters=parameters, memory=memory, time=time, delta_time=delta_time, extra=extra
        )
        # Evaluate all assignments against the same pre-adaptation state.
        evaluated = [(item.target, evaluate_value(item.value, post_context)) for item in rule.adaptation]
        for target, value in evaluated:
            root_name, path = target.split(".", 1)
            set_path(work_parameters if root_name == "parameters" else work_memory, path, value)
        validate_state_value(work_parameters)
        validate_state_value(work_memory)
        output_context = build_expression_context(
            work_graph, post_match, parameters=work_parameters, memory=work_memory,
            time=time, delta_time=delta_time, extra=extra,
        )
        outputs = _outputs(work_boundary, rule, output_context, event_id=event_id, time=time, event_index=event_index)

        # One logical epoch per committed transaction.
        work_graph.epoch = graph.epoch + 1
        return RewriteResult(
            graph=work_graph,
            boundary=work_boundary,
            parameters=work_parameters,
            memory=work_memory,
            graph_delta=delta,
            boundary_delta=boundary_delta,
            parameter_before=copy.deepcopy(parameters),
            parameter_after=copy.deepcopy(work_parameters),
            memory_before=copy.deepcopy(memory),
            memory_after=copy.deepcopy(work_memory),
            outputs=outputs,
            post_vertex_map=post_vertex_map,
            post_edge_map=post_edge_map,
        )


def _evaluate(attributes: Mapping[str, Any], context: Mapping[str, Any]) -> dict[str, Any]:
    return {name: evaluate_value(value, context) for name, value in attributes.items()}


def _record_update(
    before_map: dict[EntityId, dict[str, Any]],
    after_map: dict[EntityId, dict[str, Any]],
    entity_id: EntityId,
    change: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    before, after = change
    if not canonical_equal(before, after):
        before_map[entity_id] = before
        after_map[entity_id] = after


def _rewrite_graph(
    graph: Hypergraph, rule: Rule, match: Match, context: Mapping[str, Any], delta: GraphDelta
) -> tuple[dict[str, EntityId], dict[str, EntityId]]:
    """Delete, create and update graph entities in DPO order; return the post-state key maps."""
    # Delete matched edges before matched vertices.
    for key in sorted(rule.deleted_edge_keys):
        edge_id = match.edge_map[key]
        delta.deleted_edges[edge_id] = copy.deepcopy(graph.remove_edge(edge_id, increment_epoch=False))
    for key in sorted(rule.deleted_vertex_keys):
        vertex_id = match.vertex_map[key]
        delta.deleted_vertices[vertex_id] = copy.deepcopy(graph.remove_vertex(vertex_id, increment_epoch=False))
    vertex_map = {key: match.vertex_map[key] for key in rule.preserved_vertex_keys}
    edge_map = {key: match.edge_map[key] for key in rule.preserved_edge_keys}
    right_vertices, right_edges = rule.right.vertex_map, rule.right.edge_map

    for key in sorted(rule.created_vertex_keys):
        vertex_template = right_vertices[key]
        vertex = graph.add_vertex(
            vertex_template.type_id, _evaluate(vertex_template.attributes, context), increment_epoch=False
        )
        vertex_map[key] = vertex.entity_id
        delta.created_vertices[vertex.entity_id] = copy.deepcopy(vertex)
    for key in sorted(rule.preserved_vertex_keys):
        if right_vertices[key].attributes:
            updates = _evaluate(right_vertices[key].attributes, context)
            change = graph.set_vertex_attributes(vertex_map[key], updates, increment_epoch=False)
            _record_update(delta.updated_vertices_before, delta.updated_vertices_after, vertex_map[key], change)

    # Create RHS-only edges after all RHS vertices exist.
    for key in sorted(rule.created_edge_keys):
        edge_template = right_edges[key]
        tail = {role: tuple(vertex_map[item] for item in keys) for role, keys in edge_template.tail.items()}
        head = {role: tuple(vertex_map[item] for item in keys) for role, keys in edge_template.head.items()}
        attributes = _evaluate(edge_template.attributes, context)
        edge = graph.add_edge(edge_template.type_id, tail, head, attributes, increment_epoch=False)
        edge_map[key] = edge.entity_id
        delta.created_edges[edge.entity_id] = copy.deepcopy(edge)
    for key in sorted(rule.preserved_edge_keys):
        if right_edges[key].attributes:
            updates = _evaluate(right_edges[key].attributes, context)
            change = graph.set_edge_attributes(edge_map[key], updates, increment_epoch=False)
            _record_update(delta.updated_edges_before, delta.updated_edges_after, edge_map[key], change)
    return vertex_map, edge_map


def _handle(boundary: BoundaryState, handle_id: str) -> BoundaryHandle:
    try:
        return boundary.handles[handle_id]
    except KeyError as exc:
        raise RewriteError(f"Unknown boundary handle {handle_id!r}") from exc


def _apply_boundary_effects(
    boundary: BoundaryState, rule: Rule, vertex_map: Mapping[str, EntityId]
) -> BoundaryDelta:
    delta = BoundaryDelta()
    for effect in rule.boundary_effects:
        handle = _handle(boundary, effect.handle_id)
        if effect.kind is BoundaryEffectKind.DELETE_HANDLE:
            delta.deleted_handles[effect.handle_id] = boundary.handles.pop(effect.handle_id)
            continue
        delta.before.setdefault(effect.handle_id, handle.binding)
        match effect.kind:
            case BoundaryEffectKind.UNBIND:
                if not handle.nullable:
                    raise RewriteError(f"Handle {effect.handle_id!r} is not nullable")
                handle.binding = None
            case BoundaryEffectKind.BIND | BoundaryEffectKind.REBIND:
                assert effect.vertex_key is not None
                if effect.kind is BoundaryEffectKind.BIND and handle.binding is not None:
                    raise RewriteError(f"Handle {effect.handle_id!r} is already bound")
                handle.binding = vertex_map[effect.vertex_key]
            case _:
                assert_never(effect.kind)
        delta.after[effect.handle_id] = handle.binding
    return delta


def _check_boundary_types(graph: Hypergraph, boundary: BoundaryState) -> None:
    for handle in boundary.handles.values():
        if handle.binding is None:
            continue
        actual_type = graph.vertices[handle.binding].type_id
        if not graph.schema.is_vertex_compatible(actual_type, handle.interface_type):
            raise RewriteError(f"Boundary {handle.handle_id!r} expects {handle.interface_type}, got {actual_type}")


def _outputs(
    boundary: BoundaryState, rule: Rule, context: Mapping[str, Any], *, event_id: str, time: float, event_index: int
) -> list[OutputEvent]:
    outputs: list[OutputEvent] = []
    for offset, spec in enumerate(rule.outputs):
        if spec.handle_id not in boundary.handles:
            raise RewriteError(f"Unknown output handle {spec.handle_id!r}")
        handle = boundary.handles[spec.handle_id]
        if handle.direction not in {BoundaryDirection.OUTPUT, BoundaryDirection.BIDIRECTIONAL}:
            raise RewriteError(f"Boundary handle {spec.handle_id!r} does not permit output")
        payload = _evaluate(spec.payload, context)
        handle.validate_payload(payload)
        outputs.append(
            OutputEvent(
                event_id=stable_hash({"causing_event": event_id, "offset": offset, "handle": spec.handle_id}),
                simulation_time=time,
                event_index=event_index,
                source_handle=spec.handle_id,
                event_type=spec.event_type,
                payload=payload,
                causing_event_id=event_id,
            )
        )
    return outputs
