"""Owner-only deployment coordinator. No cog teardown or module re-import."""

from __future__ import annotations

import asyncio
import copy
import inspect
import sys
import time
from collections import Counter, deque
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from types import ModuleType
from typing import TYPE_CHECKING, Any

from discord import app_commands

from core.app_sync import _digest, sync_replacement

from .commands import Registry, declarations
from .live_code import (
    InvalidChange,
    Router,
    Source,
    Table,
    UnsafeChange,
    Update,
    prepare,
    sources,
)
from .modules import dependencies, stage_module
from .structural import check_consumers

if TYPE_CHECKING:
    from core.bot import Fishie


_GROUPS = {
    "media": ("extensions.media_effects", "utils.media_edits", "utils.ffmpeg"),
    "download": (
        "extensions.tools.downloads",
        "extensions.events.auto_download",
        "utils.downloads",
        "utils.media_sites",
        "utils.media_sources",
        "utils.converters",
        "utils.hosted_media",
    ),
    "upload": (
        "extensions.fun.upload",
        "extensions.fun.library_uploads",
        "extensions.fun.upload_progress",
        "extensions.fun.upload_review",
        "extensions.fun.post",
        "extensions.fun.video",
        "extensions.events.auto_upload",
    ),
    "tracking": (
        "extensions.logging",
        "extensions.events.statuses",
        "extensions.events.__init__",
        "extensions.events.reactions",
        "services.history",
        "services.privacy",
    ),
    "currency": ("extensions.currency", "services.economy"),
    "click": ("extensions.fun.click_reef", "services.click_reef"),
    "lastfm": ("extensions.lastfm", "services.lastfm"),
    "honeypots": ("extensions.moderation.honeypot", "services.honeypots"),
    "music": ("extensions.voicemaster",),
    "notifications": (
        "extensions.events.tasks",
        "extensions.settings.notify",
        "extensions.settings.notify_commands",
    ),
    "reminders": ("extensions.tools.reminders",),
}
_GROUPS["downloads"] = _GROUPS["download"]
_GROUPS["uploads"] = _GROUPS["upload"]
_GROUPS["effects"] = _GROUPS["media"]
_GROUPS["clickreef"] = _GROUPS["click"]


def _matches(name: str, prefix: str) -> bool:
    if prefix.endswith(".__init__"):
        return name == prefix.removesuffix(".__init__")
    return name == prefix or name.startswith(prefix + ".")


def _validate_restart(baseline: dict[str, Source]) -> None:
    for name, source in sources().items():
        if source != baseline.get(name):
            try:
                compile(source.data, name, "exec", dont_inherit=True)
            except SyntaxError as exc:
                raise InvalidChange(
                    f"{name}: syntax error on line {exc.lineno}"
                ) from None


def _dependencies(name: str, changed: set[str]) -> set[str]:
    """Direct module and from-import edges, including re-exported helpers."""
    mod = sys.modules.get(name)
    if not mod:
        return set()
    imports = set()
    for value in tuple(vars(mod).values()):
        if isinstance(value, ModuleType):
            imports.add(value.__name__)
        elif inspect.isclass(value) or inspect.isfunction(value):
            imports.add(value.__module__)
    # Importing any child sets an attribute on its package, even when the
    # package doesn't use it. Groups explicitly select their own submodules.
    return {dep for dep in imports & changed if not _matches(dep, name)}


@dataclass
class Batch:
    previous: dict[str, Source]
    table: Table
    updates: dict[str, Update]
    registry: Registry | None


def _plan(
    baseline: dict[str, Source],
    targets: tuple[str, ...],
    commands: dict[str, set[str]],
    unknown: set[str],
) -> tuple[dict[str, Source], dict[str, Update], dict[str, str], dict[str, set[str]]]:
    disk = sources()
    changed = {
        name
        for name in baseline.keys() | disk.keys()
        if name not in baseline
        or name not in disk
        or baseline[name].digest != disk[name].digest
    }
    added = disk.keys() - baseline.keys()
    for key in unknown.copy():
        module = key if key in added else f"extensions.{key}"
        if module in added:
            targets += (module,)
            unknown.remove(key)
    if unknown:
        # A newly declared command cannot be found in bot.get_command yet.
        # Resolve literal command paths without importing or executing a file.
        for module in sorted(changed & disk.keys()):
            if not module.startswith("extensions."):
                continue
            try:
                declared = declarations(disk[module].data)
            except SyntaxError:
                continue
            for family in declared.values():
                for attr, path in family.paths.items():
                    if path.casefold() in unknown:
                        commands.setdefault(module, set()).add(f"{family.owner}.{attr}")
                        unknown.remove(path.casefold())
                        targets += (module,)
            if not unknown:
                break
        if unknown:
            raise InvalidChange(
                "Unknown reload target. Use a command, extension, or pending module name."
            )
    if not changed:
        return disk, {}, {}, {}
    edges = {name: _dependencies(name, changed) for name in changed}
    packages = {
        n for n in added if (path := disk[n].path) and path.name == "__init__.py"
    }
    for name in changed & disk.keys():
        edges[name].update(dependencies(name, disk[name], changed))
        if (parent := name.rpartition(".")[0]) in packages:
            edges[name].add(parent)
    selected = changed.copy()
    if targets:
        selected.clear()
        for name in baseline.keys() | changed:
            if not any(_matches(name, p) for p in targets):
                continue
            if name in changed:
                selected.add(name)
            else:
                # The command itself may be unchanged when its imported
                # implementation is the only file the developer edited.
                selected.update(_dependencies(name, changed))
    # Publish touched dependencies as a unit. Imported function identities never change.
    todo = list(selected)
    while todo:
        for dep in edges[todo.pop()] - selected:
            selected.add(dep)
            todo.append(dep)
    ready = {}
    blocked = {}
    staged: dict[str, ModuleType] = {}
    exports = {}
    # Stage providers first so a new from-import can use a helper added to
    # another existing module in this same deployment.
    graph = {n: edges[n] - {n.rpartition(".")[0]} for n in sorted(selected)}
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError:
        # Existing modules can mutually import live functions. Preserve that
        # case without ever executing a cycle of new initializers.
        try:
            order = list(
                TopologicalSorter(
                    {n: deps & added for n, deps in graph.items() if n in added}
                ).static_order()
            )
        except CycleError as error:
            raise InvalidChange("Circular dependency between new modules.") from error
        order.extend(sorted(selected - added))
    for name in order:
        if name not in disk:
            blocked[name] = "restart: module deleted"
            continue
        try:
            if name in added:
                staged[name] = stage_module(
                    name,
                    disk[name],
                    staged,
                    name.rpartition(".")[0] in packages,
                    exports,
                )
                ready[name] = Update({}, module=staged[name])
                continue
            update = prepare(
                name, baseline[name], disk[name], commands.get(name), staged, exports
            )
            if update.bindings:
                exports[name] = update.bindings
            if update.replaced:
                check_consumers(name, update.replaced, baseline)
                check_consumers(
                    name, update.replaced, {k: disk[k] for k in changed & disk.keys()}
                )
            if (
                update.changes
                or update.families
                or update.bindings
                or update.methods
                or update.partial is None
            ):
                ready[name] = update
        except SyntaxError as error:
            raise InvalidChange(
                f"{name}: syntax error on line {error.lineno}"
            ) from None
        except UnsafeChange as error:
            blocked[name] = f"restart: {error}"
        except InvalidChange as error:
            raise InvalidChange(f"{name}: {error}") from None
    # A new helper must not be published if its caller needs startup (or
    # vice versa). Only connect modules in the selected deployment.
    for name in selected:
        for dependency in edges[name] & selected:
            edges[dependency].add(name)
    return disk, ready, blocked, edges


class ReloadManager:
    def __init__(self, bot: Fishie):
        self.bot = bot
        self.router = Router()
        self.pin = self.router.pin
        self._baseline: dict[str, Source] = {}
        self._lock = asyncio.Lock()
        self._history: deque[str] = deque(maxlen=20)
        self._rollback: Batch | None = None
        self._deferred: asyncio.Task[None] | None = None
        self._restart: asyncio.Task[None] | None = None
        self._closing = False
        self.restart_message: tuple[int, int] | None = None
        self.version = 0

    async def initialize(self) -> None:
        self._baseline = await asyncio.to_thread(sources)

    def _record(self, message: str) -> None:
        self._history.appendleft(
            f"{time.strftime('%H:%M:%S', time.gmtime())} UTC · {message}"
        )
        self.bot.logger.info("Fishie management: %s", message)

    @property
    def draining(self) -> bool:
        return self._restart is not None

    @property
    def music(self) -> Any:
        return self.bot.get_cog("Voice Master")

    def counts(self) -> dict[str, int]:
        counts = Counter(self.bot.operations.counts())
        counts.update(self.bot.service_state.counts())
        if self.music:
            counts.update(self.music.live_counts())
        return +counts

    def status(self, *, include_history: bool = True) -> str:
        mode = (
            "Stopping" if self._closing else "Draining" if self.draining else "Running"
        )
        active = self.counts()
        labels = {
            "music": "Music sessions",
            "queued": "Queued tracks",
            "phone": "Phone sessions",
            "work": "Work sessions",
            "scheduled": "Scheduled jobs",
        }
        details = " · ".join(
            f"{labels.get(key, key.capitalize())}: {n}"
            for key, n in sorted(active.items())
        )
        jobs = self.bot.download_pool.active_jobs
        lines = [
            f"{mode} · revision {self.version}",
            details or "No active operations.",
            f"Shared download jobs: {jobs}",
        ]
        if self._deferred is not None:
            lines.append("An update is waiting for active sessions to finish.")
        if include_history and self._history:
            lines.append(self._history[0])
        return "\n".join(lines)

    def _targets(
        self, args: list[str]
    ) -> tuple[tuple[str, ...], dict[str, set[str]], set[str]]:
        if not args or args == ["~"]:
            return (), {}, set()
        result = []
        unknown = set()
        commands: dict[str, set[str]] = {}
        for arg in args:
            key = arg.casefold()
            if key in _GROUPS:
                result.extend(_GROUPS[key])
                continue
            if key in self._baseline:
                result.append(key)
                continue
            if f"extensions.{key}" in self._baseline:
                result.append(f"extensions.{key}")
                continue
            found = False
            for command in (
                self.bot.resolve_command_name(key) or self.bot.get_command(key),
                self.bot.tree.get_command(key),
            ):
                if isinstance(command, app_commands.Group):
                    result.extend(
                        inspect.unwrap(c.callback).__module__
                        for c in command.walk_commands()
                        if isinstance(c, app_commands.Command)
                    )
                    found = True
                    continue
                callback = getattr(command, "callback", None)
                if callback is None:
                    continue
                target = inspect.unwrap(callback)
                # The entry point delegates to sibling modules and dynamically
                # registered commands. Select the package for its aliases too.
                if target.__module__ == "extensions.private":
                    result.append(target.__module__)
                    found = True
                    continue
                commands.setdefault(target.__module__, set()).add(target.__qualname__)
                found = True
            if not found:
                unknown.add(key)
        commands = {
            k: v for k, v in commands.items() if not any(_matches(k, p) for p in result)
        }
        return (*result, *commands), commands, unknown

    def _waiting(self, updates: dict[str, Update]) -> dict[str, str]:
        counts = self.counts()
        waiting: dict[str, str] = {}
        for name, update in updates.items():
            if update.replaced and self.router.active:
                waiting[name] = "active callbacks"
            if update.music_engine and counts.get("music"):
                waiting[name] = "music playback"
            if name.startswith(
                ("extensions.fun", "extensions.currency", "services.economy", "services.click_reef")
            ) and not name.startswith(
                ("extensions.fun.upload", "extensions.fun.video", "extensions.fun.post")
            ):
                if any(
                    counts.get(k) for k in ("games", "work", "settlements", "phone")
                ):
                    waiting[name] = "games or settlements"
        return waiting

    def _registry(self, updates: dict[str, Update]) -> Registry | None:
        families = [f for update in updates.values() for f in update.families]
        if families or any(
            u.module or u.bindings or u.methods or u.signatures
            for u in updates.values()
        ):
            return Registry(self.bot, families, updates)
        return None

    async def _publish(
        self,
        state: dict[str, Source],
        updates: dict[str, Update],
        *,
        undo: Batch | None = None,
    ) -> str:
        registry = undo.registry if undo else self._registry(updates)
        synced = False
        if registry and registry.has_apps:
            tree = registry.tree
            if undo:
                tree = copy.copy(self.bot.tree)
                tree._global_commands = registry.edits[
                    self.bot.tree, "_global_commands"
                ][0]
            synced = await sync_replacement(self.bot, tree)
        # The Discord request may have taken time. Recheck active work before
        # the synchronous swap, including when restoring an earlier revision.
        previous = self.router.current
        applying = False
        try:
            if (
                self._waiting(updates)
                or self._closing
                or (undo and registry and self.router.active)
            ):
                raise InvalidChange("work resumed during registration; retry when idle")
            if registry:
                registry.validate_modules(reverse=undo is not None)
            if undo is not None:
                self.router.current = undo.table
            else:
                self.router.publish(
                    {f: fn for u in updates.values() for f, fn in u.changes.items()}
                )
            if registry:
                applying = True
                registry.apply(reverse=undo is not None)
            if any(u.music_engine for u in updates.values()) and self.music:
                self.music.retire_idle_workers()
            self.bot.apply_command_checks()
        except BaseException:
            self.router.current = previous
            if registry and applying:
                registry.apply(reverse=undo is None)
            if synced:
                await sync_replacement(self.bot, self.bot.tree, restore=True)
            raise
        self._rollback = (
            None
            if undo is not None
            else Batch(self._baseline, previous, updates, registry)
        )
        self._baseline = (
            undo.previous
            if undo is not None
            else {
                **self._baseline,
                **{name: u.partial or state[name] for name, u in updates.items()},
            }
        )
        self.version += 1
        modules = ", ".join(sorted(updates))
        action = "Rolled back" if undo is not None else "Updated"
        message = f"{action} · revision {self.version} · {modules}"
        if synced:
            message += " · Discord commands synced"
        self._record(message)
        return message

    async def _retry(
        self, pending: dict[str, Source], updates: dict[str, Update]
    ) -> None:
        try:
            while True:
                await asyncio.sleep(3)
                async with self._lock:
                    if self.draining or self._closing:
                        return
                    if self._waiting(updates):
                        continue
                    disk = await asyncio.to_thread(sources)
                    if disk != pending:
                        self._record("Deferred files changed. Run reload again.")
                        return
                    if not self._waiting(updates):
                        await self._publish(disk, updates)
                        return
        except Exception:
            self.bot.logger.exception("Deferred reload failed")
            self._record("Deferred reload failed. Check pending changes.")
        finally:
            if self._deferred is asyncio.current_task():
                self._deferred = None

    def _cancel_deferred(self) -> None:
        if self._deferred:
            self._deferred.cancel()
            self._deferred = None
            self._record("Deferred update cancelled. Its changes remain pending.")

    async def _reload(self, args: list[str], preview: bool) -> str:
        disk, updates, blocked, edges = await asyncio.to_thread(
            _plan, self._baseline, *self._targets(args)
        )
        if not updates and not blocked:
            return "No pending Python changes for this selection."
        waiting = self._waiting(updates)
        # Do not publish half a dependency chain, even if its other half needs
        # a full restart or is currently running a game.
        for blockers, label in ((blocked, "restart"), (waiting, "waiting")):
            while True:
                dependent = {
                    n: (edges[n] & blockers.keys())
                    for n in updates.keys() - blockers.keys() - blocked.keys()
                }
                extra = {
                    n: f"{label}: linked to {min(deps)}"
                    for n, deps in dependent.items()
                    if deps
                }
                if not extra:
                    break
                blockers.update(extra)
        waiting = {k: v for k, v in waiting.items() if k not in blocked}
        hot = {
            k: u for k, u in updates.items() if k not in waiting and k not in blocked
        }
        lines = []
        if preview:
            registry = self._registry(hot)
            if registry and registry.has_apps:
                await _digest(registry.tree)
            for name, update in hot.items():
                details = [
                    ("update " if f.existing else "add ") + f.attrs[f.root].name
                    for f in update.families
                ]
                count = len(update.changes)
                if update.module:
                    details.append("add module")
                if update.bindings:
                    details.append(
                        "rebuild slash groups"
                        if "MENUS" in update.bindings
                        else f"{len(update.bindings)} module bindings"
                    )
                if update.methods:
                    details.append(f"{len(update.methods)} new methods")
                if count:
                    details.append(f"{count} function{'s' if count != 1 else ''}")
                lines.append(f"{name} · ready ({', '.join(details) or 'source only'})")
        else:
            self._cancel_deferred()
            if hot:
                lines.append(await self._publish(disk, hot))
            if waiting:
                self._deferred = asyncio.create_task(
                    self._retry(disk, {k: updates[k] for k in waiting}),
                    name="fishie-deferred-reload",
                )
        lines.extend(f"{k} · waiting for {v}" for k, v in waiting.items())
        lines.extend(f"{k} · {v}" for k, v in blocked.items())
        return "\n".join(lines)

    def _drain(self, enabled: bool) -> None:
        self.bot.operations.draining = enabled
        self.bot.service_state.set_draining(enabled)
        if self.music:
            self.music.set_draining(enabled)

    async def _finish_restart(self, force: bool) -> None:
        try:
            # Give the Discord interaction or local client time to acknowledge.
            await asyncio.sleep(1)
            if not force:
                while True:
                    await self.bot.operations.wait_idle()
                    if not self._waiting_for_shutdown():
                        break
                    await asyncio.sleep(1)
                async with asyncio.timeout(90):
                    await asyncio.to_thread(_validate_restart, self._baseline)
                    await self.bot.service_state.prepare_restart()
            if self.music:
                await self.music.prepare_restart()
            if not force and (
                self.bot.operations.active_count or self._waiting_for_shutdown()
            ):
                raise RuntimeError("Work resumed during handoff")
            self._closing = True
            if self.restart_message:
                try:
                    async with asyncio.timeout(5):
                        await self.bot.pool.execute(
                            """INSERT INTO bot_restart_state (singleton, channel_id, message_id, requested_at)
                               VALUES (TRUE, $1, $2, now())
                               ON CONFLICT (singleton) DO UPDATE SET channel_id = EXCLUDED.channel_id,
                               message_id = EXCLUDED.message_id, requested_at = now()""",
                            *self.restart_message,
                        )
                except Exception:
                    self.bot.logger.exception("Failed to save restart acknowledgement")
            self._record("Restarting")
            await self.bot.close()
        except Exception:
            self.bot.logger.exception("Restart failed")
            self._record("Restart failed. Check bot logs.")
        finally:
            if not self._closing:
                self._drain(False)
            self._restart = None

    def _waiting_for_shutdown(self) -> bool:
        counts = self.counts()
        return any(
            counts.get(k)
            for k in (
                "music",
                "games",
                "work",
                "settlements",
                "phone",
                "deliveries",
                "interactions",
            )
        )

    async def _schedule(self, args: list[str]) -> str:
        if args not in ([], ["safe"], ["cancel"], ["force"]):
            return "Usage: restart [safe|cancel|force]"
        if self._restart is not None:
            if args not in (["force"], ["cancel"]):
                return self.status()
            task = self._restart
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._restart = None
            self._drain(False)
        elif args == ["cancel"]:
            return "No restart is scheduled."
        if args == ["cancel"]:
            self._record("Restart cancelled")
            return "Restart cancelled. Fishie is accepting new work."
        force = args == ["force"]
        if not force:
            await asyncio.to_thread(_validate_restart, self._baseline)
        self._cancel_deferred()
        self.restart_message = None
        self._drain(True)
        self._restart = asyncio.create_task(
            self._finish_restart(force), name="fishie-safe-restart"
        )
        self._record("Forced restart requested" if force else "Safe restart scheduled")
        if force:
            return "Restarting now. Active operations may be interrupted."
        return (
            "Restart scheduled. Waiting for active operations to finish.\n"
            + self.status(include_history=False)
        )

    async def close(self) -> None:
        self._closing = True
        self._cancel_deferred()
        if self._restart is not None and self._restart is not asyncio.current_task():
            self._restart.cancel()
            await asyncio.gather(self._restart, return_exceptions=True)

    async def execute(self, args: list[str]) -> str:
        action, *rest = args or ["status"]
        if action == "status":
            return self.status()
        if action == "history":
            return "\n".join(self._history) or "No deployments since startup."
        if self._lock.locked():
            return "Another deployment is in progress."
        async with self._lock:
            try:
                if self._closing:
                    return "Fishie is shutting down."
                if action == "restart":
                    return await self._schedule(rest)
                if self.draining and action != "pending":
                    return "Cancel the scheduled restart before reloading."
                if action in {"deploy", "reload", "pending"}:
                    return await self._reload(rest, action == "pending")
                if action == "catalog":
                    from services.economy.catalogs import refresh_shop

                    result = await refresh_shop(self.bot)
                    self._record(result)
                    return result
                if action == "rollback":
                    batch = self._rollback
                    if batch is None:
                        return "No previous code revision to restore."
                    if self._waiting(batch.updates) or (
                        batch.registry and self.router.active
                    ):
                        return "Rollback must wait for active sessions to finish."
                    self._cancel_deferred()
                    return await self._publish(
                        batch.previous, batch.updates, undo=batch
                    )
                return "Use status, pending, deploy, reload, history, rollback, catalog or restart."
            except (InvalidChange, UnsafeChange) as error:
                message = f"Not applied: {error}"
            except Exception:
                self.bot.logger.exception("Fishie management failed")
                message = "Not applied. Check the bot logs for details."
            self._record(message)
            return message
