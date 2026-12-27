"""Stage compatible helper declarations without executing module or cog setup."""

from __future__ import annotations

import ast
import inspect
import re
from dataclasses import dataclass, field
from types import CodeType, FunctionType, ModuleType
from typing import Any

from .live_code import _BARRIERS, _BODY, InvalidChange, Source, UnsafeChange, _validate

_MISSING = object()


@dataclass
class Structure:
    source: bytes
    bindings: dict[str, Any] = field(default_factory=dict)
    methods: dict[tuple[type, str], Any] = field(default_factory=dict)
    helpers: set[str] = field(default_factory=set)
    signatures: dict[str, FunctionType] = field(default_factory=dict)
    refresh: set[str] = field(default_factory=set)
    replaced: set[str] = field(default_factory=set)


def _literal(node: ast.expr) -> Any:
    if isinstance(node, ast.Tuple):
        return tuple(_literal(item) for item in node.elts)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        if isinstance(node.operand, ast.Constant) and type(node.operand.value) in (
            float,
            int,
        ):
            return ast.literal_eval(node)
    raise UnsafeChange("expected an immutable literal")


def _flags(node: ast.expr) -> int:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _flags(node.left) | _flags(node.right)
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "re"
    ):
        flag = vars(re).get(node.attr)
        if isinstance(flag, re.RegexFlag) and not flag & re.DEBUG:
            return flag
    raise UnsafeChange("unsupported regular expression flags")


def constant(node: ast.expr, namespace: dict[str, Any]) -> Any:
    if not isinstance(node, ast.Call):
        return _literal(node)
    if (
        namespace.get("re") is re
        and ast.unparse(node.func) == "re.compile"
        and not node.keywords
        and len(node.args) in (1, 2)
    ):
        pattern = _literal(node.args[0])
        if not isinstance(pattern, (str, bytes)):
            raise InvalidChange("invalid regular expression")
        flags = _flags(node.args[1]) if len(node.args) == 2 else 0
        try:
            return re.compile(pattern, flags)
        except (re.error, TypeError, ValueError, OverflowError):
            raise InvalidChange("invalid regular expression") from None
    raise UnsafeChange("dynamic initializer")


def check_consumers(
    name: str, names: frozenset[str], sources: dict[str, Source]
) -> None:
    """A from-import or a derived constant in a sibling can retain the old value."""
    from .modules import dependencies

    keys = [key.encode() for key in names]
    for other, source in sources.items():
        if other == name or not any(key in source.data for key in (*keys, b"import *")):
            continue
        if name not in dependencies(other, source, {name}):
            continue
        for node in ast.walk(ast.parse(source.data)):
            if (
                isinstance(node, ast.ImportFrom)
                and any(
                    alias.name in names or alias.name == "*" for alias in node.names
                )
            ) or (isinstance(node, ast.Attribute) and node.attr in names):
                raise UnsafeChange(f"constant also referenced by {other}")


def _readers(tree: ast.Module, names: set[str]) -> set[str]:
    """Constants captured by a default, class or initializer need startup."""
    readers: set[str] = set()

    def visit(node: ast.AST, prefix: str = "", body: str = "") -> None:
        if (
            isinstance(node, ast.Name)
            and node.id in names
            and isinstance(node.ctx, ast.Load)
        ):
            if not body:
                raise UnsafeChange(f"{node.id} is used during initialization")
            readers.add(body)
        if isinstance(node, ast.Global) and names.intersection(node.names):
            raise UnsafeChange("runtime state cannot be replaced")
        if not body and isinstance(node, _BODY):
            for part in ast.iter_child_nodes(node):
                visit(part, prefix, prefix + node.name if part in node.body else "")
            return
        if isinstance(node, ast.ClassDef):
            prefix += node.name + "."
        for part in ast.iter_child_nodes(node):
            visit(part, prefix, body)

    visit(tree)
    return readers


def _helper(
    module: ModuleType,
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    code: CodeType,
) -> FunctionType:
    if (
        node.name.startswith(("__", "cog_", "bot_", "on_", "before_", "after_"))
        or node.name in _BARRIERS
        or node.type_params
        or code.co_freevars
        or code.co_flags & (inspect.CO_GENERATOR | inspect.CO_ASYNC_GENERATOR)
    ):
        raise UnsafeChange(f"{code.co_qualname}: unsupported helper")
    # Use the actual compiled code object. No decorators, annotations or
    # default expressions supplied by an update execute during preflight.
    defaults = tuple(_literal(n) for n in node.args.defaults)
    func = FunctionType(code, vars(module), node.name, defaults or None)
    func.__kwdefaults__ = {
        arg.arg: _literal(value)
        for arg, value in zip(node.args.kwonlyargs, node.args.kw_defaults)
        if value is not None
    } or None
    args = node.args
    func.__annotations__ = {
        arg.arg: ast.unparse(arg.annotation)
        for arg in [
            *args.posonlyargs,
            *args.args,
            *args.kwonlyargs,
            args.vararg,
            args.kwarg,
        ]
        if arg and arg.annotation
    }
    if node.returns:
        func.__annotations__["return"] = ast.unparse(node.returns)
    func.__module__ = module.__name__
    return func


def _assignments(tree: ast.Module) -> dict[str, ast.Assign]:
    return {
        node.targets[0].id: node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
    }


def _compatible(
    old: ast.FunctionDef | ast.AsyncFunctionDef,
    new: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    """Only plain helpers. Existing callers must still bind the same arguments."""
    if type(old) is not type(new) or old.decorator_list or new.decorator_list:
        return False
    before, after = old.args, new.args
    if before.vararg or before.kwarg or after.vararg or after.kwarg:
        return False
    if ast.dump(before) == ast.dump(after):
        return False
    if len(before.posonlyargs) != len(after.posonlyargs):
        return False
    for existing, updated in (
        (before.posonlyargs, after.posonlyargs),
        (before.args, after.args),
        (before.kwonlyargs, after.kwonlyargs),
    ):
        if [ast.dump(n) for n in existing] != [
            ast.dump(n) for n in updated[: len(existing)]
        ]:
            return False
    if len(after.args) - len(after.defaults) > len(before.args) - len(before.defaults):
        return False
    for index, default in enumerate(after.kw_defaults):
        if default is None and (
            index >= len(before.kw_defaults) or before.kw_defaults[index] is not None
        ):
            return False
    # Never discard state from an old default such as a cache or sentinel.
    for value in [*before.defaults, *before.kw_defaults]:
        if value is not None:
            _literal(value)
    return True


def stage_helpers(
    module: ModuleType,
    before: bytes,
    after: bytes,
    namespace: dict[str, Any],
    codes: dict[str, CodeType],
    staged: dict[str, ModuleType] | None,
) -> Structure:
    old, tree = ast.parse(before), ast.parse(after)
    result = Structure(after)
    scope = namespace.copy()
    assignments = _assignments(old)
    current = _assignments(tree)
    for name, node in current.items():
        previous = assignments.get(name)
        if not name.isupper() or (previous and ast.dump(previous) == ast.dump(node)):
            continue
        if previous is None and name in scope:
            raise UnsafeChange(f"{name} already bound")
        if previous:
            prior = constant(previous.value, scope)
            if type(scope.get(name)) is not type(prior) or scope.get(name) != prior:
                raise UnsafeChange(f"{name} has live state")
            result.replaced.add(name)
        scope[name] = result.bindings[name] = constant(node.value, scope)
    if result.replaced:
        _readers(old, result.replaced)
        result.refresh = _readers(tree, result.replaced)

    # Strip staged declarations from the outline comparison, preserving all
    # other structural checks, including guards on existing command families.
    def scan(
        items: list[ast.stmt], prior: list[ast.stmt], owner: type | None = None
    ) -> None:
        existing = {n.name: n for n in prior if isinstance(n, (*_BODY, ast.ClassDef))}
        keep = []
        for node in items:
            if (
                owner is None
                and isinstance(node, ast.Assign)
                and len(node.targets) == 1
            ):
                target = node.targets[0]
                if isinstance(target, ast.Name) and target.id in result.bindings:
                    if current.get(target.id) is not node:
                        raise UnsafeChange(f"duplicate binding {target.id}")
                    if target.id in assignments:
                        keep.append(assignments[target.id])
                    continue
            if owner is None and isinstance(node, ast.ClassDef):
                cls = scope.get(node.name)
                prev = existing.get(node.name)
                if (
                    isinstance(prev, ast.ClassDef)
                    and isinstance(cls, type)
                    and cls.__module__ == module.__name__
                ):
                    scan(node.body, prev.body, cls)
            if not isinstance(node, _BODY):
                keep.append(node)
                continue
            key = node.name if not owner else f"{owner.__name__}.{node.name}"
            if node.name in existing:
                previous = existing[node.name]
                if isinstance(previous, _BODY) and _compatible(previous, node):
                    result.signatures[key] = _helper(module, node, codes[key])
                    node.args = previous.args
                keep.append(node)
                continue
            decorator = None
            if node.decorator_list:
                if (
                    not owner
                    or len(node.decorator_list) != 1
                    or not isinstance(node.decorator_list[0], ast.Name)
                ):
                    keep.append(node)
                    continue
                decorator = {
                    "staticmethod": staticmethod,
                    "classmethod": classmethod,
                }.get(node.decorator_list[0].id)
                if not decorator or node.decorator_list[0].id in scope:
                    keep.append(node)
                    continue
            if key not in codes or key in result.helpers:
                raise UnsafeChange(f"{key}: ambiguous declaration")
            func = _helper(module, node, codes[key])
            if owner:
                if inspect.getattr_static(owner, node.name, _MISSING) is not _MISSING:
                    raise UnsafeChange(f"{key} shadows an existing attribute")
                result.methods[owner, node.name] = (
                    decorator(func) if decorator else func
                )
            else:
                if node.name in scope:
                    raise UnsafeChange(f"{key} shadows an existing binding")
                result.bindings[node.name] = scope[node.name] = func
            result.helpers.add(key)
        items[:] = keep

    scan(tree.body, old.body)
    for key in result.helpers:
        _validate(codes[key], scope, staged)
    if result.helpers or result.bindings or result.signatures:
        result.source = ast.unparse(tree).encode()
    return result
