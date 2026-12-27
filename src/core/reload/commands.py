"""Stage individual discord.py command families without running cog or module setup."""

from __future__ import annotations
import __future__

import ast
import copy
import inspect
import sys
from dataclasses import dataclass
from types import ModuleType
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from core.app_layout import build_layout

from .live_code import InvalidChange, UnsafeChange, Update, _outline, _validate
from .modules import MEDIA_MENU

_ROOTS = {
    "commands.command",
    "commands.group",
    "commands.hybrid_command",
    "commands.hybrid_group",
    "app_commands.command",
    "app.command",
}
_MEMBERS = {
    "command",
    "group",
    "autocomplete",
    "error",
    "before_invoke",
    "after_invoke",
}
_MISSING = object()
GroupNode = ast.Assign | ast.AnnAssign
Member = ast.AsyncFunctionDef | GroupNode


def _name(node: Member) -> str:
    if isinstance(node, ast.AsyncFunctionDef):
        return node.name
    target = node.targets[0] if isinstance(node, ast.Assign) else node.target
    if not isinstance(target, ast.Name):
        raise UnsafeChange("group requires a simple attribute name")
    return target.id


def _line(node: Member) -> int:
    if isinstance(node, ast.AsyncFunctionDef):
        return node.decorator_list[0].lineno
    return node.lineno


def _group_call(node: ast.stmt) -> ast.Call | None:
    if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(
        node.value, ast.Call
    ):
        if ast.unparse(node.value.func) in {
            "app_commands.Group",
            "discord.app_commands.Group",
            "app.Group",
        }:
            return node.value
    return None


@dataclass
class Declaration:
    owner: str
    members: list[Member]
    paths: dict[str, str]

    @property
    def qualified(self) -> set[str]:
        return {f"{self.owner}.{_name(node)}" for node in self.members}

    def signature(self) -> list[str]:
        result = []
        for method in self.members:
            if not isinstance(method, ast.AsyncFunctionDef):
                result.append(ast.dump(method))
                continue
            node = copy.copy(method)
            node.body = []
            result.append(ast.dump(node) + repr(ast.get_docstring(method, clean=False)))
        return result


def _decorator(node: ast.expr) -> ast.expr:
    func = node.func if isinstance(node, ast.Call) else node
    # Some of Fishie's typed groups spell this @cast(Any, stats.group)(...).
    if (
        isinstance(func, ast.Call)
        and ast.unparse(func.func) == "cast"
        and len(func.args) == 2
    ):
        return func.args[1]
    return func


def declarations(data: bytes) -> dict[str, Declaration]:
    result: dict[str, Declaration] = {}
    for cls in ast.parse(data).body:
        if not isinstance(cls, ast.ClassDef):
            continue
        by_member: dict[str, Declaration] = {}
        for node in cls.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and (
                group := _group_call(node)
            ):
                attr = _name(node)
                kwargs = {kw.arg: kw.value for kw in group.keywords}
                parent = kwargs.get("parent")
                if parent is None:
                    family = Declaration(cls.name, [], {})
                    result[f"{cls.name}.{attr}"] = family
                    prefix = ""
                elif isinstance(parent, ast.Name) and parent.id in by_member:
                    family = by_member[parent.id]
                    prefix = family.paths[parent.id] + " "
                else:
                    continue
                label = kwargs.get("name")
                family.paths[attr] = prefix + (
                    str(label.value) if isinstance(label, ast.Constant) else attr
                )
                family.members.append(node)
                by_member[attr] = family
                continue
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            for decorator in node.decorator_list:
                call = decorator if isinstance(decorator, ast.Call) else None
                func = _decorator(decorator)
                if not isinstance(func, ast.Attribute) or not isinstance(
                    func.value, ast.Name
                ):
                    continue
                parent = func.value.id
                if f"{parent}.{func.attr}" in _ROOTS:
                    family = Declaration(cls.name, [], {})
                    result[f"{cls.name}.{node.name}"] = family
                    prefix = ""
                elif parent in by_member and func.attr in _MEMBERS:
                    family = by_member[parent]
                    prefix = family.paths.get(parent, "") + " "
                else:
                    continue
                family.members.append(node)
                by_member[node.name] = family
                if func.attr in {"command", "group", "hybrid_command", "hybrid_group"}:
                    name = node.name
                    if call:
                        arg = next(
                            (kw.value for kw in call.keywords if kw.arg == "name"),
                            call.args[0] if call.args else None,
                        )
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            name = arg.value
                    family.paths[node.name] = prefix + name
                break
    return result


def selected_source(before: bytes, after: bytes, requested: set[str]) -> bytes:
    """Keep the original definitions of other edited commands in the baseline."""
    old = declarations(before)
    original = before.splitlines(keepends=True)
    lines = after.splitlines(keepends=True)
    edits = []
    for key, family in declarations(after).items():
        if requested.intersection(family.qualified):
            continue
        prior = old.get(key)
        if prior and prior.signature() == family.signature():
            continue
        methods = {_name(m): m for m in prior.members} if prior else {}
        for node in family.members:
            previous = methods.get(_name(node))
            replacement = (
                original[_line(previous) - 1 : previous.end_lineno] if previous else []
            )
            edits.append((_line(node) - 1, node.end_lineno, replacement))
    for start, end, replacement in sorted(edits, reverse=True):
        lines[start:end] = replacement
    return b"".join(lines) if edits else after


@dataclass
class Family:
    owner: type
    root: str
    existing: set[str]
    attrs: dict[str, Any]

    @property
    def qualified(self) -> set[str]:
        return {f"{self.owner.__name__}.{attr}" for attr in self.attrs}


def _validate_definition(
    method: ast.AsyncFunctionDef,
    parents: set[str],
    namespace: dict[str, Any],
    *,
    extension: bool = False,
) -> None:
    # Only declarative registration is run. In particular never permit a
    # subcommand decorator to mutate a group in the live module.
    for decorator in method.decorator_list:
        func = _decorator(decorator)
        name = ast.unparse(func)
        root = name.partition(".")[0]
        if root in {"commands", "app_commands", "app"} and namespace.get(root) is (
            commands if root == "commands" else app_commands
        ):
            continue
        if not extension and name in {"lastfm_command", "interaction_only"}:
            continue
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            if func.value.id in parents and func.attr in _MEMBERS:
                continue
        raise UnsafeChange(f"{method.name}: custom registration decorator")
    # Keep side effects out of defaults and decorator arguments.
    header = copy.copy(method)
    header.body = []
    for node in ast.walk(header):
        if isinstance(node, ast.Call) and node not in method.decorator_list:
            if ast.unparse(node.func) not in {
                "commands.param",
                "commands.parameter",
                "app_commands.Choice",
                "app.Choice",
                "app_commands.locale_str",
                "discord.Permissions",
                "cast",
            }:
                raise UnsafeChange(f"{method.name}: dynamic registration expression")


def _validate_group(
    node: GroupNode, groups: set[str], namespace: dict[str, Any]
) -> None:
    call = _group_call(node)
    if (
        not call
        or call.args
        or (isinstance(node, ast.Assign) and len(node.targets) != 1)
    ):
        raise UnsafeChange("unsupported slash group declaration")
    if isinstance(node, ast.AnnAssign) and any(
        isinstance(n, ast.Call) for n in ast.walk(node.annotation)
    ):
        raise UnsafeChange("dynamic group annotation")
    module = ast.unparse(call.func).split(".")[0]
    if namespace.get(module) is not (discord if module == "discord" else app_commands):
        raise UnsafeChange("unknown slash group constructor")
    for kw in call.keywords:
        if kw.arg == "parent":
            if not isinstance(kw.value, ast.Name) or kw.value.id not in groups:
                raise UnsafeChange("parent must belong to the staged group")
        elif kw.arg not in {
            "name",
            "description",
            "nsfw",
            "guild_only",
            "auto_locale_strings",
            "default_permissions",
            "allowed_installs",
            "allowed_contexts",
            "extras",
        }:
            raise UnsafeChange("unsupported slash group options")
        elif isinstance(kw.value, ast.Call) and ast.unparse(kw.value.func) in {
            "discord.Permissions",
            "app_commands.AppInstallationType",
            "app_commands.AppCommandContext",
            "app.AppInstallationType",
            "app.AppCommandContext",
        }:
            if kw.value.args or any(
                not isinstance(k.value, ast.Constant) for k in kw.value.keywords
            ):
                raise UnsafeChange("dynamic group permissions")
        else:
            try:
                ast.literal_eval(kw.value)
            except (TypeError, ValueError):
                raise UnsafeChange("dynamic slash group option") from None


def validate_extension(
    cog: ast.ClassDef,
    setup: ast.AsyncFunctionDef,
    namespace: dict[str, Any],
    data: bytes,
) -> None:
    """Only allow registration equivalent to adding a plain command cog."""
    from core.cog import Cog

    bases = {
        "commands.Cog": namespace.get("commands") is commands,
        "Cog": namespace.get("Cog") in (Cog, commands.Cog),
    }
    if (
        len(cog.bases) != 1
        or not bases.get(ast.unparse(cog.bases[0]))
        or cog.decorator_list
        or cog.type_params
        or cog.name.startswith("_")
        or any(
            k.arg != "name"
            or not isinstance(k.value, ast.Constant)
            or not isinstance(k.value.value, str)
            for k in cog.keywords
        )
    ):
        raise UnsafeChange("unsupported cog class or inheritance")

    def plain(method: ast.FunctionDef | ast.AsyncFunctionDef, args: list[str]) -> bool:
        params = method.args
        return (
            not method.decorator_list
            and not method.type_params
            and [arg.arg for arg in params.args] == args
            and not (
                params.defaults
                or params.posonlyargs
                or params.kwonlyargs
                or params.vararg
                or params.kwarg
            )
            and len(method.body) == 1
        )

    # Verify the setup shape without ever calling it. All other methods must be
    # part of a recognized command declaration (not listeners or cog hooks).
    declared = {m.lineno for f in declarations(data).values() for m in f.members}
    if not declared:
        raise UnsafeChange("extension has no commands")
    names: set[str] = set()
    groups: set[str] = set()
    init = False
    for node in cog.body:
        if isinstance(node, ast.Pass):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, ast.FunctionDef) and node.name == "__init__" and not init:
            if (
                not plain(node, ["self", "bot"])
                or ast.unparse(node.body[0]) != "self.bot = bot"
            ):
                raise UnsafeChange("cog constructor has startup logic")
            init = True
            continue
        if node.lineno not in declared or not isinstance(
            node, (ast.Assign, ast.AnnAssign, ast.AsyncFunctionDef)
        ):
            raise UnsafeChange(f"non-command cog member on line {node.lineno}")
        name = _name(node)
        if name in names or name.startswith(("_", "cog_", "bot_")):
            raise UnsafeChange(f"reserved or duplicate cog member: {name}")
        if isinstance(node, ast.AsyncFunctionDef):
            _validate_definition(node, names, namespace, extension=True)
        else:
            _validate_group(node, groups, namespace)
            groups.add(name)
        names.add(name)
    expected = f"await bot.add_cog({cog.name}({'bot' if init else ''}))"
    if not plain(setup, ["bot"]) or ast.unparse(setup.body[0]) != expected:
        raise UnsafeChange("extension setup must only register its cog")


def _build(
    module: ModuleType,
    declaration: Declaration,
    existing: set[str],
    flags: int,
    namespace: dict[str, Any],
) -> Family:
    owner = vars(module).get(declaration.owner)
    if not isinstance(owner, type) or not issubclass(owner, commands.Cog):
        raise UnsafeChange("not a loaded cog")
    members = declaration.members
    names: set[str] = set()
    groups: set[str] = set()
    for method in members:
        name = _name(method)
        if name in names or name.startswith(("__", "bot_", "cog_")):
            raise InvalidChange(f"invalid or duplicate command member: {name}")
        if isinstance(method, ast.AsyncFunctionDef):
            _validate_definition(method, names, namespace)
        else:
            _validate_group(method, groups, namespace)
            groups.add(name)
        names.add(name)
    if not existing.issubset(names):
        raise UnsafeChange("command removals or method renames")
    # Recreate only the plain class namespace for this root and its children.
    # No imports, class bases, initializers, listeners or live groups are run.
    cls = ast.ClassDef(
        name=owner.__name__,
        bases=[],
        keywords=[],
        body=list(members),
        decorator_list=[],
        type_params=[],
    )
    tree = ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[]))
    scope: dict[str, Any] = {}
    try:
        exec(
            compile(
                tree,
                module.__file__ or module.__name__,
                "exec",
                flags=flags,
                dont_inherit=True,
            ),
            namespace,
            scope,
        )
    except Exception as error:
        raise InvalidChange(
            f"{_name(members[0])}: invalid command definition ({type(error).__name__})"
        ) from error
    attrs = vars(scope[owner.__name__])
    return Family(
        owner, _name(members[0]), existing, {_name(m): attrs[_name(m)] for m in members}
    )


def _guards(method: ast.AsyncFunctionDef) -> list[str]:
    return [
        ast.dump(d)
        for d in method.decorator_list
        if not (
            isinstance(d, ast.Call)
            and isinstance(d.func, ast.Attribute)
            and d.func.attr
            in {
                "command",
                "group",
                "hybrid_command",
                "hybrid_group",
                "describe",
                "rename",
                "autocomplete",
                "choices",
            }
        )
    ]


def plan_families(
    module: ModuleType,
    before: bytes,
    after: bytes,
    requested: set[str] | None,
    compiled: Any,
    namespace: dict[str, Any],
    staged: dict[str, ModuleType] | None = None,
) -> tuple[Family, ...]:
    old, new = declarations(before), declarations(after)
    if old.keys() - new.keys():
        raise UnsafeChange("command removals or method renames")
    pending = {
        key: family
        for key, family in new.items()
        if key not in old or old[key].signature() != family.signature()
    }
    omit = {name for family in pending.values() for name in family.qualified}
    if not pending or _outline(before, omit)[0] != _outline(after, omit)[0]:
        raise UnsafeChange("imports or non-command definitions changed")
    if requested and any(
        not requested.intersection(f.qualified) for f in pending.values()
    ):
        raise UnsafeChange(
            "other command definitions changed; reload the module together"
        )

    from .live_code import _codes

    codes = {c.co_qualname: c for c in _codes(compiled)}
    flags = compiled.co_flags & __future__.annotations.compiler_flag
    result = []
    for key, family in pending.items():
        prior = {_name(m): m for m in old[key].members} if key in old else {}
        for node in family.members:
            previous = prior.get(_name(node))
            if not isinstance(node, ast.AsyncFunctionDef):
                if previous is not None and ast.dump(previous) != ast.dump(node):
                    raise UnsafeChange(
                        f"{_name(node)}: existing group configuration changed"
                    )
                continue
            if previous is not None:
                if not isinstance(previous, ast.AsyncFunctionDef):
                    raise UnsafeChange("command member type changed")
                if _guards(previous) != _guards(node):
                    raise UnsafeChange(f"{node.name}: checks or cooldowns changed")
                if ast.dump(previous) == ast.dump(node):
                    continue
            code = codes[f"{family.owner}.{node.name}"]
            if code.co_freevars or code.co_flags & inspect.CO_ASYNC_GENERATOR:
                raise UnsafeChange(f"{node.name}: incompatible callback")
            _validate(code, namespace, staged)
        result.append(_build(module, family, set(prior), flags, namespace))
    return tuple(result)


def _paths(root: Any) -> set[str]:
    children = root.walk_commands() if hasattr(root, "walk_commands") else ()
    return {root.qualified_name, *(cmd.qualified_name for cmd in children)}


def _app(root: Any) -> Any:
    return (
        getattr(root, "app_command", None)
        if isinstance(root, commands.Command)
        else root
    )


def _keep_app_checks(previous: Any, replacement: Any) -> None:
    # App cooldown state lives inside a predicate closure, not _buckets.
    # Guard decorators have already been checked for compatibility.
    if not previous or not replacement:
        return
    if isinstance(previous, app_commands.Group):
        for child in previous.commands:
            _keep_app_checks(child, replacement.get_command(child.name))
    else:
        replacement.checks = previous.checks.copy()


class Registry:
    """Copy the affected indexes; publication and reversal have no await points."""

    def __init__(
        self, bot: Any, families: list[Family], updates: dict[str, Update] | None = None
    ):
        self.edits: dict[tuple[Any, str], tuple[Any, Any]] = {}
        self.modules = {
            name: u.module for name, u in (updates or {}).items() if u.module
        }
        for name, update in (updates or {}).items():
            if update.module:
                parent, _, child = name.rpartition(".")
                package = self.modules.get(parent) or sys.modules[parent]
                if child in vars(package) and vars(package)[child] is not update.module:
                    raise InvalidChange(f"{name}: name already in use")
                self._set(package, child, update.module)
            for key, value in (update.bindings or {}).items():
                self._set(sys.modules[name], key, value)
            for func, replacement in (update.signatures or {}).items():
                # The dispatcher forwards the actual arguments, so each pinned
                # implementation continues to use its own defaults.
                self.edits[func, "__signature__"] = (
                    inspect.signature(func),
                    inspect.signature(replacement),
                )
                for field in ("__defaults__", "__kwdefaults__", "__annotations__"):
                    self.edits[func, field] = (
                        getattr(func, field),
                        getattr(replacement, field),
                    )
            for (cls, key), value in (update.methods or {}).items():
                if key in vars(cls) or any(
                    isinstance(cog, cls)
                    and inspect.getattr_static(cog, key, _MISSING) is not _MISSING
                    for cog in bot.cogs.values()
                ):
                    raise UnsafeChange(f"{cls.__name__}.{key} already exists")
                self._set(cls, key, value)
        self.bot = bot
        self.text: Any = commands.core.GroupMixin()
        self.text.case_insensitive = bot.case_insensitive
        self.text.all_commands = copy.copy(bot.all_commands)
        self.tree = copy.copy(bot.tree)
        declared = getattr(bot.tree, "_declared_commands", None)
        self.tree._declared_commands = None
        self.tree._global_commands = (
            declared if declared is not None else bot.tree._global_commands
        ).copy()
        self.has_apps = False
        extensions = [
            module
            for name, module in self.modules.items()
            if name.rpartition(".")[0] == "extensions"
        ]
        if extensions:
            self._stage_extensions(extensions)
        for family in families:
            self._stage(family)
        if (
            updates
            and (menu := updates.get(MEDIA_MENU))
            and menu.bindings
            and "MENUS" in menu.bindings
        ):
            self._stage_menus(menu.bindings)
        if families or extensions:
            self._set(bot, "all_commands", self.text.all_commands)
        if self.has_apps:
            if declared is not None:
                self._set(bot.tree, "_declared_commands", self.tree._global_commands)
                self.tree._declared_commands = self.tree._global_commands
                try:
                    self.tree._global_commands = build_layout(
                        self.tree._global_commands
                    )
                except (ValueError, app_commands.AppCommandError) as error:
                    raise InvalidChange(f"invalid slash layout: {error}") from error
                for command in self.tree._global_commands.values():
                    self.bot.prepare_app_command(command)
            self._set(bot.tree, "_global_commands", self.tree._global_commands)

    def _set(self, obj: Any, name: str, value: Any) -> None:
        self.edits[obj, name] = (vars(obj).get(name, _MISSING), value)

    def _replace_list(self, obj: Any, name: str, old: set[Any], new: list[Any]) -> None:
        current = (
            self.edits[obj, name][1]
            if (obj, name) in self.edits
            else getattr(obj, name)
        )
        self._set(obj, name, type(current)([c for c in current if c not in old] + new))

    def _stage_extensions(self, modules: list[ModuleType]) -> None:
        # Mirror only the command indexes of Bot.add_cog. No live setup,
        # checks, listeners or services are touched while building the preview.
        bot = self.bot
        if not {"_BotBase__cogs", "_BotBase__extensions"} <= vars(bot).keys():
            raise UnsafeChange("unsupported discord.py registration layout")
        cogs, extensions = dict(bot.cogs), dict(bot.extensions)
        for module in modules:
            cls = next(
                v
                for v in vars(module).values()
                if inspect.isclass(v)
                and v.__module__ == module.__name__
                and issubclass(v, commands.Cog)
            )
            try:
                cog = cls(bot) if "__init__" in vars(cls) else cls()
                if cog.qualified_name in cogs or module.__name__ in extensions:
                    raise InvalidChange(f"{module.__name__}: cog already registered")
                cogs[cog.qualified_name] = cog
                extensions[module.__name__] = module
                apps = list(cog.get_app_commands())
                for command in cog.walk_commands():
                    command.cog = cog
                    if command.parent is None:
                        self.text.add_command(command)
                        if app := _app(command):
                            apps.append(app)
                for app in apps:
                    if getattr(app, "_guild_ids", None) is not None:
                        raise UnsafeChange("guild-scoped commands")
                    if isinstance(app, app_commands.Group) and any(
                        isinstance(g, app_commands.Group) and not g.commands
                        for g in (app, *app.walk_commands())
                    ):
                        raise InvalidChange(f"{app.name}: empty slash group")
                    bot.prepare_app_command(app)
                    self.tree.add_command(app)
                    self.has_apps = True
            except (InvalidChange, UnsafeChange):
                raise
            except Exception as error:
                raise InvalidChange(
                    f"{module.__name__}: registration failed ({type(error).__name__})"
                ) from error
        self._set(bot, "_BotBase__cogs", cogs)
        self._set(bot, "_BotBase__extensions", extensions)
        self._set(
            bot, "_extensions", [*bot._extensions, *(m.__name__ for m in modules)]
        )

    def _stage_menus(self, tables: dict[str, Any]) -> None:
        module = sys.modules[MEDIA_MENU]
        cog = self.bot.get_cog("Media Effects")
        if not cog:
            raise UnsafeChange("media effects not loaded")
        try:
            groups = module.build_groups(
                cog, tables["MENUS"], tables["GROUP_DESCRIPTIONS"]
            )
            old = {root for root in cog.get_app_commands() if root.name in module.MENUS}
            new = {root.name: root for root in groups}
            for root in old:
                replacement = new.get(root.name)
                if not replacement or not _paths(root) <= _paths(replacement):
                    raise UnsafeChange(f"/{root.name}: renamed or missing command")
                if self.tree.remove_command(root.name) is not root:
                    raise InvalidChange(
                        "media group registration changed during reload"
                    )
                _keep_app_checks(root, replacement)
            for group in groups:
                self.bot.prepare_app_command(group)
                self.tree.add_command(group)
            self._replace_list(cog, "__cog_app_commands__", old, groups)
            roots = self.edits[cog, "__cog_app_commands__"][1]
            for name, metadata in module.slash_paths(roots).items():
                command = self.text.get_command(name)
                if not command or command.cog is not cog:
                    raise InvalidChange(f"unknown media command: {name}")
                self._set(command, "extras", command.extras | metadata)
            self.has_apps = True
        except (UnsafeChange, InvalidChange):
            raise
        except Exception as error:
            raise InvalidChange(
                f"invalid media group ({type(error).__name__})"
            ) from error

    def _stage(self, family: Family) -> None:
        owner = family.owner
        cogs = [c for c in self.bot.cogs.values() if isinstance(c, owner)]
        if (
            len(cogs) != 1
            or cogs[0].__cog_is_app_commands_group__
            or cogs[0].__cog_settings__
        ):
            raise UnsafeChange(f"{owner.__name__}: unsupported cog binding")
        cog = cogs[0]
        old_root = getattr(cog, family.root) if family.existing else None
        root = family.attrs[family.root]
        if old_root is not None and (
            type(root) is not type(old_root) or not _paths(old_root) <= _paths(root)
        ):
            raise UnsafeChange(f"{family.root}: renamed or missing command")
        old_app, app = _app(old_root), _app(root)
        if old_app and (not app or not _paths(old_app) <= _paths(app)):
            raise UnsafeChange(f"{family.root}: renamed or missing slash command")
        if any(getattr(a, "_guild_ids", None) is not None for a in (app, old_app)):
            raise UnsafeChange("guild-scoped commands")
        if isinstance(old_root, commands.Command):
            if self.text.remove_command(old_root.name) is not old_root:
                raise InvalidChange("text registration changed during reload")
        if old_app and self.tree.remove_command(old_app.name) is not old_app:
            raise InvalidChange("slash registration changed during reload")
        _keep_app_checks(old_app, app)
        old_text, old_pure = set(), set()
        text, pure = [], []
        for attr, item in family.attrs.items():
            previous = getattr(cog, attr, None)
            if attr not in family.existing:
                if hasattr(cog, attr) or (cog, attr) in self.edits:
                    raise InvalidChange(f"{attr}: existing cog attribute")
            elif attr not in vars(owner) or type(previous) is not type(item):
                # Cog methods are bound on the instance, unlike their plain
                # function counterparts on the class.
                if not (inspect.isfunction(item) and inspect.ismethod(previous)):
                    raise UnsafeChange(f"{attr}: command binding changed")
            self._set(owner, attr, item)
            if isinstance(item, commands.Command):
                if isinstance(previous, commands.Command):
                    if previous.qualified_name != item.qualified_name:
                        raise UnsafeChange(f"{attr}: command name or parent changed")
                    old_text.add(previous)
                    item._buckets = previous._buckets
                    item._max_concurrency = previous._max_concurrency
                    item.enabled = previous.enabled
                    item.checks = previous.checks.copy()
                item.cog = cog
                text.append(item)
            elif isinstance(item, (app_commands.Command, app_commands.Group)):
                if isinstance(item, app_commands.Command):
                    item.binding = cog
                else:
                    if not item.commands:
                        raise InvalidChange(f"{item.qualified_name}: empty slash group")
                    item.__discord_app_commands_error_handler__ = getattr(
                        cog, "__discord_app_commands_error_handler__", None
                    )
                if (
                    isinstance(previous, (app_commands.Command, app_commands.Group))
                    and previous.parent is None
                ):
                    old_pure.add(previous)
                if item.parent is None:
                    pure.append(item)
            else:
                continue
            self._set(cog, attr, item)
        self._replace_list(cog, "__cog_commands__", old_text, text)
        self._replace_list(cog, "__cog_app_commands__", old_pure, pure)
        try:
            if isinstance(root, commands.Command):
                self.text.add_command(root)
            if app:
                self.has_apps = True
                if pure:
                    self.bot.prepare_app_command(app)
                self.tree.add_command(app)
        except Exception as error:
            raise InvalidChange(
                f"{root.name}: command name, alias or slash definition conflicts ({type(error).__name__})"
            ) from error

    def validate_modules(self, *, reverse: bool) -> None:
        # A lazy import can race a slow Discord sync. Never overwrite it.
        for name, module in self.modules.items():
            if sys.modules.get(name, _MISSING) is not (module if reverse else _MISSING):
                raise InvalidChange(f"{name}: import changed during registration")
        for (obj, key), pair in self.edits.items():
            if (
                isinstance(obj, (ModuleType, type))
                and vars(obj).get(key, _MISSING) is not pair[int(reverse)]
            ):
                raise InvalidChange(
                    f"{obj.__name__}.{key}: binding changed during registration"
                )

    def apply(self, *, reverse: bool = False) -> None:
        for name, module in self.modules.items():
            if reverse:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        for (obj, name), values in self.edits.items():
            value = values[0 if reverse else 1]
            if value is _MISSING:
                if name in vars(obj):
                    delattr(obj, name)
            else:
                setattr(obj, name, value)
