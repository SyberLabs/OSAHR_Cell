"""Keep generated experiment modules in the small pure-Python task language.

Docker is the host isolation boundary. This additional gate prevents candidate
modules from controlling the pytest/probe interpreter that measures them.
"""
from __future__ import annotations

import ast

_BUILTIN_CALLS = {"ValueError", "TypeError", "abs", "bool", "dict", "enumerate", "int", "isinstance",
                  "len", "list", "max", "min", "range", "set", "sorted",
                  "str", "sum", "tuple", "type", "zip"}
_METHOD_CALLS = {"append", "copy", "get", "items", "keys", "lower", "pop",
                 "setdefault", "strip", "update", "upper", "values"}
_FORBIDDEN_NODES = (ast.AsyncFunctionDef, ast.Await, ast.ClassDef, ast.Delete,
                    ast.Global, ast.ImportFrom, ast.Lambda, ast.Nonlocal,
                    ast.Yield, ast.YieldFrom)


_CONTROL_FLOW_NAMES = {"SystemExit", "KeyboardInterrupt", "BaseException"}


def validate_module(source: str) -> None:
    if len(source.encode("utf-8")) > 50_000:
        raise ValueError("candidate_source_too_large")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError("candidate_syntax_invalid") from exc
    for statement in tree.body:
        reason = _top_level_error(statement)
        if reason:
            raise ValueError(reason)
    local_functions = {item.name for item in tree.body if isinstance(item, ast.FunctionDef)}
    for node in ast.walk(tree):
        reason = _node_error(node, tree.body, local_functions)
        if reason:
            raise ValueError(reason)


def _top_level_error(statement: ast.stmt) -> str | None:
    if isinstance(statement, ast.Import):
        allowed = all(alias.name == "json" and not alias.asname for alias in statement.names)
        return None if allowed else "candidate_import_forbidden"
    if isinstance(statement, ast.FunctionDef):
        return "candidate_decorator_forbidden" if statement.decorator_list else None
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
        return None
    return "candidate_top_level_effect"


def _node_error(node: ast.AST, body: list[ast.stmt], local_functions: set[str]) -> str | None:
    if isinstance(node, _FORBIDDEN_NODES):
        return "candidate_construct_forbidden"
    if isinstance(node, ast.Import) and node not in body:
        return "candidate_import_forbidden"
    if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
        return "candidate_reflection_forbidden"
    if isinstance(node, ast.Name) and node.id.startswith("_") and node.id != "_":
        return "candidate_reflection_forbidden"
    if isinstance(node, ast.Name) and node.id in _CONTROL_FLOW_NAMES:
        return "candidate_control_flow_forbidden"
    if isinstance(node, ast.Call) and not _allowed_call(node.func, local_functions):
        return "candidate_call_forbidden"
    return None


def _allowed_call(fn: ast.expr, local_functions: set[str]) -> bool:
    if isinstance(fn, ast.Name):
        return fn.id in _BUILTIN_CALLS or fn.id in local_functions
    if isinstance(fn, ast.Attribute):
        json_call = isinstance(fn.value, ast.Name) and fn.value.id == "json" and fn.attr in {"loads", "dumps"}
        return json_call or fn.attr in _METHOD_CALLS
    return False
