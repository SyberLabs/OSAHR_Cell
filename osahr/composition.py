"""Structural composition of compatible open hypergraph models."""

from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from collections.abc import Callable, Iterable
from typing import Any

from .boundary import BoundaryDirection, BoundaryState
from .canonical import canonical_equal
from .errors import ValidationError
from .graph import Hypergraph
from .ids import EntityId
from .model import Model
from .pattern import Rule
from .schema import Schema


@dataclass(frozen=True, slots=True)
class Wire:
    left_component: str
    left_handle: str
    right_component: str
    right_handle: str


@dataclass(slots=True)
class CompositionResult:
    model: Model
    vertex_maps: dict[str, dict[EntityId, EntityId]]
    edge_maps: dict[str, dict[EntityId, EntityId]]
    handle_maps: dict[str, dict[str, str]]
    rule_maps: dict[str, dict[str, str]]


class _UnionFind:
    def __init__(self, items: Iterable[tuple[str, EntityId]]) -> None:
        self.parent = {item: item for item in items}

    def find(self, item: tuple[str, EntityId]) -> tuple[str, EntityId]:
        parent = self.parent[item]
        if parent != item:
            self.parent[item] = self.find(parent)
        return self.parent[item]

    def union(self, left: tuple[str, EntityId], right: tuple[str, EntityId]) -> None:
        root_left = self.find(left)
        root_right = self.find(right)
        if root_left != root_right:
            self.parent[max(root_left, root_right)] = min(root_left, root_right)


def _merge_flat_state(
    destination: dict[str, Any],
    source: dict[str, Any],
    *,
    label: str,
) -> None:
    for key, value in source.items():
        if key in destination and not canonical_equal(destination[key], value):
            raise ValidationError(
                f"Conflicting {label} key {key!r}; use disjoint names or equal initial values"
            )
        destination[key] = copy.deepcopy(value)


Node = tuple[str, EntityId]
AttributeMerger = Callable[[list[dict[str, Any]]], dict[str, Any]]


def compose_structural(
    components: dict[str, Model],
    wires: Iterable[Wire],
    *,
    composite_model_id: str = "composite",
    namespace: int = 0xC05A,
    merge_vertex_attributes: AttributeMerger | None = None,
    retain_wired_handles: bool = False,
) -> CompositionResult:
    schema = _shared_schema(components)
    nodes = [(name, vertex_id) for name, model in components.items() for vertex_id in model.graph.vertices]
    union_find = _UnionFind(nodes)
    consumed = _join_wires(components, list(wires), schema, union_find)
    hidden = set() if retain_wired_handles else consumed

    graph = Hypergraph(schema, namespace=namespace)
    vertex_maps = _merge_vertices(graph, components, nodes, union_find, merge_vertex_attributes)
    edge_maps = _copy_edges(graph, components, vertex_maps)
    graph.validate()
    graph.epoch = 0
    boundary, handle_maps = _compose_boundary(components, vertex_maps, hidden)
    rules, rule_maps = _compose_rules(components, handle_maps, hidden)
    parameters: dict[str, Any] = {}
    memory: dict[str, Any] = {}
    for component_name in sorted(components):
        _merge_flat_state(parameters, components[component_name].parameters, label="parameter")
        _merge_flat_state(memory, components[component_name].memory, label="memory")
    model = Model(
        graph=graph,
        boundary=boundary,
        rules=tuple(rules),
        parameters=parameters,
        memory=memory,
        model_id=composite_model_id,
    )
    return CompositionResult(model, vertex_maps, edge_maps, handle_maps, rule_maps)


def _shared_schema(components: dict[str, Model]) -> Schema:
    if not components:
        raise ValidationError("At least one component is required")
    unsupported = [name for name, model in components.items() if model.adaptive_parameters or model.rule_templates]
    if unsupported:
        raise ValidationError(
            "Structural composition cannot preserve adaptive parameters or rule templates "
            f"for components {sorted(unsupported)!r}"
        )
    if len({model.graph.schema.hash for model in components.values()}) != 1:
        raise ValidationError("Structural composition currently requires identical schemas")
    return next(iter(components.values())).graph.schema


def _join_wires(
    components: dict[str, Model], wires: list[Wire], schema: Schema, union_find: _UnionFind
) -> set[tuple[str, str]]:
    """Identify the vertices each wire connects; return the consumed (component, handle) pairs."""
    consumed: set[tuple[str, str]] = set()
    for wire in wires:
        try:
            left = components[wire.left_component].boundary.handles[wire.left_handle]
            right = components[wire.right_component].boundary.handles[wire.right_handle]
        except KeyError as exc:
            raise ValidationError(f"Unknown component or boundary in wire {wire}") from exc
        if left.binding is None or right.binding is None:
            raise ValidationError("Cannot structurally wire an unbound boundary")
        if left.direction == right.direction and left.direction is not BoundaryDirection.BIDIRECTIONAL:
            raise ValidationError("A wire must connect compatible input/output directions")
        left_type = components[wire.left_component].graph.vertices[left.binding].type_id
        right_type = components[wire.right_component].graph.vertices[right.binding].type_id
        compatible = schema.is_vertex_compatible(left_type, right_type)
        if not (compatible or schema.is_vertex_compatible(right_type, left_type)):
            raise ValidationError(
                f"Cannot identify incompatible interface types {left_type!r} and {right_type!r}"
            )
        union_find.union((wire.left_component, left.binding), (wire.right_component, right.binding))
        consumed |= {(wire.left_component, wire.left_handle), (wire.right_component, wire.right_handle)}
    return consumed


def _merged_attributes(attrs_list: list[dict[str, Any]], merge: AttributeMerger | None) -> dict[str, Any]:
    if merge is not None:
        return merge([copy.deepcopy(item) for item in attrs_list])
    merged: dict[str, Any] = {}
    for source in attrs_list:
        for key, value in source.items():
            if key in merged and not canonical_equal(merged[key], value):
                raise ValidationError(f"Conflicting attributes while identifying wired vertices: {key!r}")
            merged[key] = copy.deepcopy(value)
    return merged


def _merge_vertices(
    graph: Hypergraph,
    components: dict[str, Model],
    nodes: list[Node],
    union_find: _UnionFind,
    merge: AttributeMerger | None,
) -> dict[str, dict[EntityId, EntityId]]:
    groups: dict[Node, list[Node]] = {}
    for node in nodes:
        groups.setdefault(union_find.find(node), []).append(node)
    vertex_maps: dict[str, dict[EntityId, EntityId]] = {name: {} for name in components}
    for root in sorted(groups):
        members = sorted(groups[root])
        sources = [components[name].graph.vertices[vertex_id] for name, vertex_id in members]
        chosen_type = sources[0].type_id
        for vertex in sources[1:]:
            if graph.schema.is_vertex_compatible(vertex.type_id, chosen_type):
                chosen_type = vertex.type_id
            elif not graph.schema.is_vertex_compatible(chosen_type, vertex.type_id):
                raise ValidationError("Wired vertex group has incompatible types")
        attributes = _merged_attributes([vertex.attributes for vertex in sources], merge)
        created = graph.add_vertex(chosen_type, attributes, increment_epoch=False)
        for component_name, old_id in members:
            vertex_maps[component_name][old_id] = created.entity_id
    return vertex_maps


def _copy_edges(
    graph: Hypergraph, components: dict[str, Model], vertex_maps: dict[str, dict[EntityId, EntityId]]
) -> dict[str, dict[EntityId, EntityId]]:
    edge_maps: dict[str, dict[EntityId, EntityId]] = {name: {} for name in components}
    for component_name in sorted(components):
        source = components[component_name].graph
        ids = vertex_maps[component_name]
        for edge in sorted(source.edges.values(), key=lambda item: item.entity_id):
            tail = {role: tuple(ids[v] for v in members) for role, members in source._role_mapping(edge.tail).items()}
            head = {role: tuple(ids[v] for v in members) for role, members in source._role_mapping(edge.head).items()}
            created = graph.add_edge(edge.type_id, tail, head, copy.deepcopy(edge.attributes), increment_epoch=False)
            edge_maps[component_name][edge.entity_id] = created.entity_id
    return edge_maps


def _compose_boundary(
    components: dict[str, Model], vertex_maps: dict[str, dict[EntityId, EntityId]], hidden: set[tuple[str, str]]
) -> tuple[BoundaryState, dict[str, dict[str, str]]]:
    boundary = BoundaryState()
    handle_maps: dict[str, dict[str, str]] = {name: {} for name in components}
    for component_name in sorted(components):
        for handle_id, handle in sorted(components[component_name].boundary.handles.items()):
            if (component_name, handle_id) in hidden:
                continue
            new_handle_id = f"{component_name}::{handle_id}"
            handle_maps[component_name][handle_id] = new_handle_id
            binding = None if handle.binding is None else vertex_maps[component_name][handle.binding]
            boundary.add(
                replace(
                    handle,
                    handle_id=new_handle_id,
                    binding=binding,
                    payload_schema=copy.deepcopy(handle.payload_schema),
                    metadata={"component": component_name, **copy.deepcopy(handle.metadata)},
                )
            )
    return boundary, handle_maps


def _compose_rules(
    components: dict[str, Model], handle_maps: dict[str, dict[str, str]], hidden: set[tuple[str, str]]
) -> tuple[list[Rule], dict[str, dict[str, str]]]:
    rules: list[Rule] = []
    rule_maps: dict[str, dict[str, str]] = {name: {} for name in components}
    for component_name in sorted(components):
        handles = handle_maps[component_name]
        for rule in components[component_name].rules:
            referenced = {effect.handle_id for effect in rule.boundary_effects} | {
                output.handle_id for output in rule.outputs
            }
            unavailable = {handle_id for handle_id in referenced if (component_name, handle_id) in hidden}
            if unavailable:
                raise ValidationError(
                    f"Rules in component {component_name!r} reference consumed wired handles "
                    f"{sorted(unavailable)!r}; retain the handles or remove those effects"
                )
            new_rule_id = f"{component_name}::{rule.rule_id}"
            rule_maps[component_name][rule.rule_id] = new_rule_id
            rules.append(
                replace(
                    rule,
                    rule_id=new_rule_id,
                    boundary_effects=tuple(
                        replace(e, handle_id=handles.get(e.handle_id, f"{component_name}::{e.handle_id}"))
                        for e in rule.boundary_effects
                    ),
                    outputs=tuple(
                        replace(o, handle_id=handles.get(o.handle_id, f"{component_name}::{o.handle_id}"))
                        for o in rule.outputs
                    ),
                )
            )
    return rules, rule_maps
