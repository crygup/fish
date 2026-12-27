"""Stage additive imports and stateless helper modules without running startup code."""

from __future__ import annotations
import __future__

import ast
import sys
from importlib.util import module_from_spec, resolve_name, spec_from_file_location
from types import ModuleType
from typing import Any

from .live_code import (
    InvalidChange,
    Source,
    UnsafeChange,
    _codes,
    _validate,
    check_scope,
)

Import = ast.Import | ast.ImportFrom
MEDIA_MENU = "extensions.media_effects.slash"


def menu_changes(before: bytes, after: bytes) -> dict[str, Any] | None:
    """Rebuild generated groups with the loaded factory and only literal input."""

    def separate(source: bytes) -> tuple[str, dict[str, Any]]:
        tree = ast.parse(source)
        values: dict[str, Any] = {}
        for node in tree.body:
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in {
                "MENUS",
                "GROUP_DESCRIPTIONS",
            }:
                try:
                    value = ast.literal_eval(node.value)
                except (TypeError, ValueError):
                    raise UnsafeChange("dynamic media menu definitions") from None
                if not isinstance(value, dict) or target.id in values:
                    raise InvalidChange("invalid media menu table")
                values[target.id] = value
                node.value = ast.Constant(None)
        return ast.dump(tree), values

    original, old = separate(before)
    updated, new = separate(after)
    if old == new:
        return None
    if original != updated or len(new) != 2:
        raise UnsafeChange("reload media menu data separately from its builder")
    return new


def _base(node: ast.ImportFrom, package: str) -> str:
    try:
        return resolve_name("." * node.level + (node.module or ""), package)
    except (ImportError, ValueError) as error:
        raise UnsafeChange("unresolved relative import") from error


def dependencies(name: str, source: Source, changed: set[str]) -> set[str]:
    """The live import graph cannot know about a newly added import yet."""
    package = (
        name
        if source.path and source.path.name == "__init__.py"
        else name.rpartition(".")[0]
    )
    paths: set[str] = set()
    try:
        for node in ast.walk(ast.parse(source.data)):
            if isinstance(node, ast.Import):
                paths.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = _base(node, package)
                paths.add(base)
                paths.update(f"{base}.{alias.name}" for alias in node.names)
    except (SyntaxError, UnsafeChange):
        # Only selected modules should report syntax errors.
        pass
    return (paths & changed) - {name}


def _bind(
    node: Import,
    package: str,
    staged: dict[str, ModuleType],
    exports: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read already loaded exports; never call import hooks or lazy __getattr__."""

    def resolve(name: str) -> ModuleType:
        module = staged.get(name) or sys.modules.get(name)
        if not isinstance(module, ModuleType):
            raise UnsafeChange(f"import {name} isn't loaded")
        return module

    result: dict[str, Any] = {}
    for alias in node.names:
        if alias.name == "*":
            raise UnsafeChange("wildcard import")
        if isinstance(node, ast.Import):
            resolve(alias.name)
            root = alias.name.split(".")[0]
            result[alias.asname or root] = resolve(alias.name if alias.asname else root)
        else:
            base = _base(node, package)
            key = alias.asname or alias.name
            if f"{base}.{alias.name}" in staged:
                result[key] = staged[f"{base}.{alias.name}"]
                continue
            parent = resolve(base)
            if exports and alias.name in exports.get(base, {}):
                result[key] = exports[base][alias.name]
            elif alias.name in vars(parent):
                result[key] = vars(parent)[alias.name]
            else:
                result[key] = resolve(f"{base}.{alias.name}")
    return result


def added_imports(
    module: ModuleType,
    before: bytes,
    after: bytes,
    staged: dict[str, ModuleType],
    exports: dict[str, dict[str, Any]] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Remove only additive imports from the structural comparison."""
    original = {
        ast.dump(n): n
        for n in ast.parse(before).body
        if isinstance(n, (ast.Import, ast.ImportFrom))
    }
    tree = ast.parse(after)
    additions: dict[str, Any] = {}
    keep = []
    trimmed = False
    for node in tree.body:
        if (
            not isinstance(node, (ast.Import, ast.ImportFrom))
            or ast.dump(node) in original
        ):
            keep.append(node)
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            raise UnsafeChange("future imports changed")
        # Extending "from . import a" to "from . import a, b" should behave
        # exactly like adding a separate import for b.
        trimmed = True
        if isinstance(node, ast.ImportFrom):
            aliases = {ast.dump(alias) for alias in node.names}
            for prior in original.values():
                if (
                    isinstance(prior, ast.ImportFrom)
                    and node.module == prior.module
                    and node.level == prior.level
                    and all(ast.dump(a) in aliases for a in prior.names)
                ):
                    keep.append(prior)
        for key, value in _bind(
            node, module.__package__ or "", staged, exports
        ).items():
            if key.startswith("__"):
                raise UnsafeChange(f"reserved import name {key}")
            if key in vars(module) or key in additions:
                if vars(module).get(key) is not value:
                    raise UnsafeChange(f"import would replace {key}")
            else:
                additions[key] = value
    if not trimmed:
        return after, {}
    tree.body = keep
    return ast.unparse(tree).encode(), additions


def stage_module(
    name: str,
    source: Source,
    staged: dict[str, ModuleType],
    new_package: bool = False,
    exports: dict[str, dict[str, Any]] | None = None,
) -> ModuleType:
    """Materialize helpers or a declarative extension in an isolated namespace."""
    check_scope(name)
    parent, _, child = name.rpartition(".")
    package = staged.get(parent) or sys.modules.get(parent)
    path = source.path
    extension = parent == "extensions"
    if not path or (path.name == "__init__.py" and not extension):
        raise UnsafeChange("new package requires startup")
    if not child.isidentifier() or (
        not new_package and (not package or not hasattr(package, "__path__"))
    ):
        raise UnsafeChange("parent package is not loaded")
    if name in sys.modules or (package and child in vars(package)):
        raise UnsafeChange("module name already in use")
    spec = spec_from_file_location(name, path)
    if not spec:
        raise UnsafeChange("unknown module location")
    module = module_from_spec(spec)
    namespace = vars(module)
    tree = ast.parse(source.data)
    compile(tree, str(path), "exec", dont_inherit=True)
    definitions = []
    seen = set(namespace)
    cog = setup = None
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            if any(alias.name != "annotations" for alias in node.names):
                raise UnsafeChange("unsupported future import")
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for key, value in _bind(
                node, module.__package__ or parent, staged, exports
            ).items():
                if key.startswith("__") or key in seen:
                    raise UnsafeChange(f"duplicate module binding {key}")
                seen.add(key)
                namespace[key] = value
            continue

        if extension and isinstance(node, ast.ClassDef) and cog is None:
            cog = node
            key = node.name
            literals = []
        elif (
            extension
            and isinstance(node, ast.AsyncFunctionDef)
            and node.name == "setup"
        ):
            setup = node
            key = node.name
            literals = []
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.decorator_list
                or node.type_params
                or node.name in {"setup", "teardown"}
            ):
                raise UnsafeChange(
                    f"{node.name}: decorated, generic or startup function"
                )
            key = node.name
            literals = [*node.args.defaults, *node.args.kw_defaults]
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) != 1 or not isinstance(targets[0], ast.Name):
                raise UnsafeChange("only simple module constants are supported")
            key = targets[0].id
            literals = [node.value]
        else:
            raise UnsafeChange(
                f"module setup ({type(node).__name__} on line {node.lineno})"
            )
        if key.startswith("__") or key in seen:
            raise UnsafeChange(f"reserved or duplicate name {key}")
        seen.add(key)
        if (
            isinstance(node, ast.Assign)
            and key.isupper()
            and isinstance(node.value, ast.Call)
        ):
            from .structural import constant

            namespace[key] = constant(node.value, namespace)
            continue
        for value in literals:
            if value is not None:
                try:
                    if any(isinstance(n, ast.Call) for n in ast.walk(value)):
                        raise ValueError
                    ast.literal_eval(value)
                except (TypeError, ValueError):
                    raise UnsafeChange(
                        f"{key}: nonliteral initializer or default"
                    ) from None
        definitions.append(node)

    if extension:
        from .commands import validate_extension

        if cog is None or setup is None:
            raise UnsafeChange("expected one command-only cog with setup")
        validate_extension(cog, setup, namespace, source.data)
    tree.body = definitions
    code = compile(
        tree,
        str(path),
        "exec",
        flags=__future__.annotations.compiler_flag,
        dont_inherit=True,
    )
    try:
        exec(code, namespace)
    except Exception as error:
        raise InvalidChange(
            f"could not stage module ({type(error).__name__})"
        ) from error
    for func in _codes(code):
        _validate(func, namespace, staged)
    return module
