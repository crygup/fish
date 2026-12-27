"""Versioned function bodies for Fishie. Never execute module initialization twice.

The registered function keeps its identity, including imported aliases, bound methods,
Discord checks, listeners and Loop references. Only compatible implementations are
routed. A request takes one immutable snapshot of the routing table for its lifetime.
"""

from __future__ import annotations

import ast
import builtins
import dis
import hashlib
import inspect
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import CodeType, FunctionType, ModuleType
from typing import TYPE_CHECKING, Any

from utils.paths import SOURCE_ROOT

if TYPE_CHECKING:
    from .commands import Family

_BARRIERS = {
    "__init__",
    "__new__",
    "__init_subclass__",
    "setup",
    "teardown",
    "register",
    "unregister",
    "attach",
    "on_ready",
    "cog_load",
    "cog_unload",
    "cog_check",
    "bot_check",
    "bot_check_once",
    "dispatch_timers",
    "wait_for_active_timers",
    "interaction_check",
    "prepare_restart",
    "set_draining",
    "retire_idle_workers",
}
_BODY = (ast.FunctionDef, ast.AsyncFunctionDef)
Table = dict[FunctionType, FunctionType]


class UnsafeChange(Exception):
    """Requires a different deployment boundary; never skip or mark it applied."""


class InvalidChange(Exception):
    """Cannot safely install this deployment."""


@dataclass(frozen=True)
class Source:
    data: bytes
    digest: str
    # A targeted command can advance without publishing other changes in its file.
    overrides: dict[str, str] | None = None
    path: Path | None = None

    @classmethod
    def read(cls, path: Path) -> Source:
        data = path.read_bytes()
        return cls(data, hashlib.sha256(data).hexdigest(), path=path)


def sources(root: Path = SOURCE_ROOT) -> dict[str, Source]:
    """Only application code. Do not follow symlinks or scan user uploads."""
    files = list(root.glob("*.py"))
    for package in ("extensions", "utils", "core", "services", "web_api"):
        files.extend((root / package).rglob("*.py"))
    result = {}
    for path in files:
        relative = path.relative_to(root)
        if path.resolve() != path or (
            "private" in relative.parts
            and relative.parent != Path("extensions/private")
        ):
            continue
        name = ".".join(relative.with_suffix("").parts)
        result[name.removesuffix(".__init__")] = Source.read(path)
    return result


def _outline(data: bytes, omit: set[str] | None = None) -> tuple[str, dict[str, str]]:
    """Compare registration metadata separately from executable bodies."""
    tree = ast.parse(data)
    bodies: dict[str, str] = {}

    def visit(items: list[ast.stmt], prefix: str) -> None:
        if omit:
            from .commands import _group_call, _name

            items[:] = [
                node
                for node in items
                if not (isinstance(node, _BODY) and prefix + node.name in omit)
                and not (
                    isinstance(node, (ast.Assign, ast.AnnAssign))
                    and _group_call(node)
                    and prefix + _name(node) in omit
                )
            ]
        for node in items:
            if isinstance(node, ast.ClassDef):
                visit(node.body, prefix + node.name + ".")
            elif isinstance(node, _BODY):
                qual = prefix + node.name
                if qual in bodies:
                    # Overloads and property setters aren't independently replaceable.
                    continue
                bodies[qual] = ast.dump(ast.Module(body=node.body, type_ignores=[]))
                doc = ast.get_docstring(node, clean=False)
                node.body = [ast.Expr(ast.Constant(doc))] if doc is not None else []
            elif not prefix and isinstance(node, ast.Assign) and len(node.targets) == 1:
                if (
                    isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == "_ROUTES"
                ):
                    bodies["<routes>"] = ast.dump(node.value)
                    node.value = ast.Constant(None)

    visit(tree.body, "")
    return ast.dump(tree), bodies


def _codes(code: CodeType) -> Iterator[CodeType]:
    for obj in code.co_consts:
        if isinstance(obj, CodeType):
            yield obj
            yield from _codes(obj)


def _function(module: ModuleType, qual: str) -> FunctionType:
    obj: Any = module
    for part in qual.split("."):
        obj = inspect.getattr_static(obj, part, None)
    if isinstance(obj, (staticmethod, classmethod)):
        obj = obj.__func__
    elif isinstance(obj, property):
        obj = obj.fget
    else:
        obj = getattr(obj, "callback", getattr(obj, "coro", obj))
    if isinstance(obj, FunctionType):
        obj = inspect.unwrap(obj)
    if (
        not isinstance(obj, FunctionType)
        or obj.__module__ != module.__name__
        or obj.__qualname__ != qual
    ):
        raise UnsafeChange(f"{qual} is wrapped or not directly bound")
    if (
        obj.__closure__
        or inspect.isgeneratorfunction(obj)
        or inspect.isasyncgenfunction(obj)
    ):
        raise UnsafeChange(f"{qual} owns a closure or generator")
    return obj


def _implementation(
    func: FunctionType, code: CodeType, namespace: dict[str, Any]
) -> FunctionType:
    copy = FunctionType(code, namespace, func.__name__, func.__defaults__)
    copy.__kwdefaults__ = func.__kwdefaults__
    return copy


def _validate(
    code: CodeType,
    namespace: dict[str, Any],
    staged: dict[str, ModuleType] | None = None,
) -> None:
    for body in (code, *_codes(code)):
        for instruction in dis.get_instructions(body):
            if instruction.opname in {"LOAD_GLOBAL", "LOAD_FROM_DICT_OR_GLOBALS"}:
                name = instruction.argval
                if name not in namespace and name not in vars(builtins):
                    raise InvalidChange(f"{code.co_qualname}: unknown global {name}")
            elif instruction.opname == "IMPORT_NAME":
                # No executing arbitrary imports inside the running bot for preflight.
                name = instruction.argval
                if (
                    name
                    and name not in sys.modules
                    and name not in (staged or {})
                    and not any(mod.endswith("." + name) for mod in (staged or {}))
                    and not any(mod.endswith("." + name) for mod in tuple(sys.modules))
                ):
                    raise UnsafeChange(f"{code.co_qualname}: unverified lazy import")


@dataclass
class Update:
    changes: Table
    music_engine: bool = False
    partial: Source | None = None
    families: tuple[Family, ...] = ()
    module: ModuleType | None = None
    bindings: dict[str, Any] | None = None
    methods: dict[tuple[type, str], Any] | None = None
    signatures: dict[FunctionType, FunctionType] | None = None
    replaced: frozenset[str] = frozenset()


def check_scope(name: str) -> None:
    if not name.startswith(("extensions.", "utils.", "services.")) or name.startswith(
        (
            "extensions.owner",
            "extensions.context",
            "extensions.jishaku",
            "extensions.voicemaster.runtime",
            "services.economy.catalogs",
            "utils.credentials",
            "utils.network",
            "utils.ytdlp_safe",
            "utils.shop_catalog",
        )
    ):
        raise UnsafeChange("runtime or startup code")


def prepare(
    name: str,
    old: Source,
    new: Source,
    requested: set[str] | None = None,
    staged: dict[str, ModuleType] | None = None,
    exports: dict[str, dict[str, Any]] | None = None,
) -> Update:
    module = sys.modules.get(name)
    if module is None or not module.__file__:
        raise UnsafeChange("not loaded")
    filename = module.__file__
    partial = None
    try:
        compiled = compile(new.data, filename, "exec", dont_inherit=True)
        before, previous = _outline(old.data)
        after, current = _outline(new.data)
        if requested and before != after:
            from .commands import selected_source

            subset = selected_source(old.data, new.data, requested)
            if subset != new.data:
                new = partial = Source(subset, "partial", path=new.path)
                after, current = _outline(subset)
    except SyntaxError as exc:
        raise InvalidChange(f"syntax error on line {exc.lineno}") from None
    previous.update(old.overrides or {})
    changed = {key for key, body in current.items() if previous.get(key) != body}
    if not changed and before == after:
        return Update({}, partial=partial)
    check_scope(name)
    namespace = vars(module)
    bindings: dict[str, Any] = {}
    methods = {}
    signatures: dict[str, FunctionType] = {}
    replaced = frozenset()
    codes = {c.co_qualname: c for c in _codes(compiled)}
    structural = new.data
    if before != after:
        from .modules import MEDIA_MENU, added_imports, menu_changes

        if name == MEDIA_MENU and (tables := menu_changes(old.data, new.data)):
            return Update({}, bindings=tables)

        structural, bindings = added_imports(
            module, old.data, new.data, staged or {}, exports
        )
        if structural != new.data:
            after = _outline(structural)[0]
        if bindings:
            namespace = namespace | bindings
    if before != after:
        from .structural import stage_helpers

        additions = stage_helpers(
            module, old.data, structural, namespace, codes, staged
        )
        if additions.helpers or additions.bindings or additions.signatures:
            structural = additions.source
            after = _outline(structural)[0]
            bindings.update(additions.bindings)
            namespace = namespace | additions.bindings
            methods = additions.methods
            signatures = additions.signatures
            replaced = frozenset(additions.replaced)
            changed.update(additions.refresh)
            changed.update(signatures)
            changed.difference_update(additions.helpers)
            if requested:
                requested = requested | additions.refresh | set(signatures)
    families = ()
    if before != after:
        from .commands import plan_families

        families = plan_families(
            module, old.data, structural, requested, compiled, namespace, staged
        )
        for family in families:
            changed.difference_update(family.qualified)
    if requested:
        selected = set(requested)
        # Follow chains of delegated helpers, including nested callbacks.
        todo = list(selected)
        while todo:
            callback = todo.pop()
            if callback not in codes:
                continue
            scope = callback.rpartition(".")[0]
            for body in (codes[callback], *_codes(codes[callback])):
                for child in body.co_names:
                    for target in (child, f"{scope}.{child}"):
                        if target in codes and target not in selected:
                            selected.add(target)
                            todo.append(target)
        if changed - selected:
            # Keep unrelated bodies pending even if the new parser has changed
            # the file's outline. This also handles a later on-disk revert.
            partial = Source(
                new.data,
                "partial",
                {k: previous[k] for k in changed - selected},
                new.path,
            )
            changed &= selected
    if "<routes>" in changed or name == "utils.media_sites":
        if name != "utils.media_sites":
            raise UnsafeChange("module constants changed")
        # A separate namespace keeps old tables available to in-flight requests.
        # Only a literal table may change, never the module's executable setup.
        tree = ast.parse(new.data)
        table = next(
            n.value
            for n in tree.body
            if isinstance(n, ast.Assign)
            and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id == "_ROUTES"
        )
        try:
            routes = ast.literal_eval(table)
            if not isinstance(routes, dict) or not all(
                isinstance(s, str)
                and isinstance(p, tuple)
                and len(p) == 2
                and all(isinstance(x, str) for x in p)
                for s, p in routes.items()
            ):
                raise ValueError
            patterns, hosts = namespace["build_routes"](routes)
            namespace = dict(
                namespace, _ROUTES=routes, _PAGE_PATTERNS=patterns, _BY_HOST=hosts
            )
        except Exception as exc:
            raise InvalidChange("invalid media route table") from exc
        changed = {key for key in current if key != "<routes>"}
    changes: Table = {}
    updated_signatures: Table = {}
    engine = False
    for qual in sorted(changed):
        member = qual.split(".")[-1]
        if member in _BARRIERS or member.startswith(("before_", "after_", "__")):
            raise UnsafeChange(f"{qual} is a lifecycle hook")
        code = codes.get(qual)
        func = _function(module, qual)
        if (
            code is None
            or code.co_freevars
            or code.co_flags & (inspect.CO_GENERATOR | inspect.CO_ASYNC_GENERATOR)
        ):
            raise UnsafeChange(f"{qual} has incompatible state")
        _validate(code, namespace, staged)
        if qual in signatures:
            changes[func] = updated_signatures[func] = signatures[qual]
        else:
            # Added bindings are staged for validation, then published to the
            # real globals. Don't fork mutable module state into a shadow dict.
            runtime = namespace if name == "utils.media_sites" else vars(module)
            changes[func] = _implementation(func, code, runtime)
        if name.startswith("extensions.voicemaster"):
            engine |= (
                name != "extensions.voicemaster"
                or qual.startswith(
                    ("_PlaybackSource.", "_YtDlpPipeAudio.", "VoicePlayer.")
                )
                or member
                in {
                    "_run_player",
                    "_start_worker_locked",
                    "_stream_url",
                    "_playback_audio",
                    "_ensure_voice",
                    "_disconnect_if_empty",
                }
            )
    return Update(
        changes,
        engine,
        partial,
        families,
        bindings=bindings,
        methods=methods,
        signatures=updated_signatures,
        replaced=replaced,
    )


def _resolve() -> Callable[..., Any]:
    raise RuntimeError("unbound routing template")


def _dispatch(*args: Any, **kwargs: Any) -> Any:
    return _resolve()(*args, **kwargs)


async def _dispatch_async(*args: Any, **kwargs: Any) -> Any:
    return await _resolve()(*args, **kwargs)


@dataclass
class _Pin:
    table: Table | None


class Router:
    def __init__(self) -> None:
        self.current: Table = {}
        self.active = 0
        self._installed: set[FunctionType] = set()
        self._pin: ContextVar[_Pin | None] = ContextVar("fishie_version", default=None)

    def capture(self) -> Callable[[], AbstractContextManager[None]]:
        """A temporary view can resume the version which built its buttons."""
        outer = self._pin.get()
        table = outer.table if outer and outer.table is not None else self.current
        return lambda: self._use(table)

    @contextmanager
    def pin(self) -> Iterator[None]:
        outer = self._pin.get()
        if outer is not None and outer.table is not None:
            yield
            return
        with self._use(self.current):
            yield

    @contextmanager
    def _use(self, table: Table) -> Iterator[None]:
        scope = _Pin(table)
        token = self._pin.set(scope)
        self.active += 1
        try:
            yield
        finally:
            # Timers/workers created by a command inherit contextvars. They must
            # not hold an obsolete implementation after that request has ended.
            scope.table = None
            self.active -= 1
            self._pin.reset(token)

    def _install(self, func: FunctionType) -> None:
        if func in self._installed:
            return
        original = _implementation(func, func.__code__, func.__globals__)

        def select() -> FunctionType:
            pin = self._pin.get()
            table = pin.table if pin and pin.table is not None else self.current
            return table.get(func, original)

        key = f"__fishie_body_{id(func)}"
        template = _dispatch_async if inspect.iscoroutinefunction(func) else _dispatch
        forward = template.__code__.replace(
            co_name=func.__name__,
            co_qualname=func.__qualname__,
            co_names=(key,),
        )
        # Install once. Until the single table swap below, every call still
        # reaches its old body, even if a later installation fails.
        func.__globals__[key] = select
        setattr(func, "__signature__", inspect.signature(func))
        func.__code__ = forward
        self._installed.add(func)

    def publish(self, changes: Table) -> None:
        for func in changes:
            self._install(func)
        self.current = self.current | changes
