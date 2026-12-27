"""Fishie management over a private Linux socket. No HTTP route or bot token."""

from __future__ import annotations

import argparse
import asyncio
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import socket
import stat
import struct
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

_INSTANCES = ("new", "testing", "legacy")
_ACTIONS = (
    "status",
    "pending",
    "deploy",
    "reload",
    "history",
    "rollback",
    "catalog",
    "restart",
)
_ROOT = Path(__file__).resolve().parents[2]
_REQUEST_LIMIT = 4096
# The manager shares these owner-facing responses with Discord. A refused
# deployment must still give shell callers a failing exit status.
_REFUSED = (
    "Not applied",
    "Another deployment is in progress.",
    "Fishie is shutting down.",
    "Cancel the scheduled restart",
    "No previous code revision",
    "Rollback must wait",
    "No restart is scheduled.",
    "Usage:",
)


def _directory(instance: str) -> Path:
    if instance not in _INSTANCES:
        raise ValueError("Invalid Fishie instance.")
    return Path("/tmp") / f"fishie-{os.geteuid()}-{instance}"


def _check_path(path: Path, expected: int) -> None:
    info = path.lstat()
    if info.st_uid != os.geteuid() or info.st_mode != expected:
        raise PermissionError("Unsafe Fishie control path or permissions.")


def _same_user(connection: socket.socket) -> bool:
    creds = connection.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII")
    )
    return struct.unpack("iII", creds)[1] == os.geteuid()


def _validate(args: list[str]) -> None:
    if not (
        isinstance(args, list)
        and 1 <= len(args) <= 32
        and args[0] in _ACTIONS
        and (len(args) == 1 or args[0] in {"pending", "deploy", "reload", "restart"})
        and (args[0] != "restart" or args[1:] in ([], ["safe"], ["cancel"], ["force"]))
        and all(
            isinstance(arg, str)
            and re.fullmatch(r"[a-zA-Z0-9_~][a-zA-Z0-9_~. -]{0,119}", arg)
            for arg in args
        )
    ):
        raise ValueError("Invalid management command.")


class Control:
    def __init__(
        self, instance: str, execute: Callable[[list[str]], Awaitable[str]]
    ) -> None:
        self.directory = _directory(instance)
        self.execute = execute
        self._server: asyncio.Server | None = None
        self._lock: int | None = None

    async def start(self) -> None:
        if self._server is not None:
            return
        self.directory.mkdir(mode=0o700, exist_ok=True)
        _check_path(self.directory, stat.S_IFDIR | 0o700)
        # asyncio's path= API unlinks an existing socket, even a live one.
        # Serialize stale-socket cleanup and bind it ourselves instead.
        lock = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        listener = socket.socket(socket.AF_UNIX)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = self.directory / "control.sock"
            if path.exists() or path.is_symlink():
                _check_path(path, stat.S_IFSOCK | 0o600)
                with socket.socket(socket.AF_UNIX) as probe:
                    probe.setblocking(False)
                    if probe.connect_ex(str(path)) != errno.ECONNREFUSED:
                        raise OSError("Fishie control socket is already in use.")
                path.unlink()
            listener.bind(str(path))
            path.chmod(0o600)
            self._server = await asyncio.start_unix_server(
                self._handle, sock=listener, limit=_REQUEST_LIMIT, backlog=8
            )
        except BaseException:
            listener.close()
            os.close(lock)
            raise
        self._lock = lock

    async def close(self) -> None:
        if self._server is None:
            return
        server, self._server = self._server, None
        server.close()
        server.close_clients()
        try:
            await server.wait_closed()
        finally:
            if self._lock is not None:
                os.close(self._lock)
                self._lock = None

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            if not _same_user(writer.get_extra_info("socket")):
                return
            line = await asyncio.wait_for(reader.readline(), timeout=3)
            if not line.endswith(b"\n"):
                return
            args = json.loads(line)
            _validate(args)
            try:
                result = await self.execute(args)
                refused = result.startswith(_REFUSED) or (
                    args[0] in {"deploy", "reload"} and " · restart:" in result
                )
                response = [not refused, result]
            except Exception as error:
                logging.getLogger(__name__).error(
                    "Control command failed: %s", type(error).__name__
                )
                response = [False, "Fishie could not complete that command."]
            writer.write(json.dumps(response).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), timeout=5)
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            writer.close()


def _request(instance: str, args: list[str]) -> tuple[bool, str]:
    directory = _directory(instance)
    _check_path(directory, stat.S_IFDIR | 0o700)
    path = directory / "control.sock"
    _check_path(path, stat.S_IFSOCK | 0o600)
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(120)
        client.connect(str(path))
        if not _same_user(client):
            raise PermissionError("Fishie control socket has the wrong owner.")
        client.sendall(json.dumps(args).encode() + b"\n")
        with client.makefile("rb") as stream:
            line = stream.readline(1024 * 1024)
        if not line:
            raise ConnectionError("Fishie closed the control connection.")
        success, message = json.loads(line)
        return success, message


def _build_inputs(*, baked: bool = False) -> dict[str, str]:
    """Only these inputs are baked into the image; Python sources are mounted."""
    font_installer = "src/files/fonts/fetch_media_fonts.py"
    groups = {
        "Rust": [
            "native/Cargo.toml",
            "native/Cargo.lock",
            "native/build.rs",
            *(str(p.relative_to(_ROOT)) for p in (_ROOT / "native/src").rglob("*.rs")),
        ],
        "dependencies": ["requirements.txt", "requirements.in"],
        "image": ["Dockerfile", font_installer, "fishctl"],
        "Compose": ["compose.production.yaml"],
    }
    results = {}
    for group, files in groups.items():
        digest = hashlib.sha256()
        for name in sorted(files):
            file = _ROOT / name
            # The live src mount hides the installer used to build the image.
            if baked and name == font_installer:
                file = Path("/opt/fishie/fonts/fetch_media_fonts.py")
            digest.update(name.encode() + b"\0")
            digest.update(
                hashlib.sha256(file.read_bytes()).digest() if file.is_file() else b"-"
            )
        results[group] = digest.hexdigest()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="fishctl",
        description="Use 'deploy [targets...]' to hot reload compatible changes. "
        "Restart-only changes stay pending. With no arguments, show status.",
    )
    parser.add_argument(
        "--local", action="store_true", help="Connect as the bot user without Docker."
    )
    parser.add_argument(
        "--instance", choices=_INSTANCES, help="Local instance (default: new)."
    )
    parser.add_argument("--compare", help=argparse.SUPPRESS)
    parser.add_argument("action", choices=_ACTIONS, nargs="?", default="status")
    parser.add_argument(
        "targets", nargs="*", help="Reload target(s), or restart force/cancel."
    )
    parser.add_argument(
        "--safe",
        action="store_true",
        help="Wait for active work (default for restart).",
    )
    options = parser.parse_args()
    args = [options.action, *options.targets]
    if options.safe and args != ["restart"]:
        parser.error("--safe only applies to restart")
    if options.instance and not options.local:
        parser.error("--instance requires --local")
    try:
        _validate(args)
        if not options.local:
            command = [
                *([] if os.geteuid() == 0 else ["sudo", "-n"]),
                "docker",
                "compose",
                "-f",
                "compose.production.yaml",
                "exec",
                "-T",
                "fishie-new",
                "python",
                "-B",
                "/app/fishctl",
                "--local",
            ]
            if options.action in {"pending", "status", "deploy", "reload"}:
                command.extend(["--compare", json.dumps(_build_inputs())])
            return subprocess.run([*command, *args], cwd=_ROOT, check=False).returncode
        if options.compare:
            host = json.loads(options.compare)
            if not isinstance(host, dict):
                raise ValueError("Invalid host build fingerprint.")
            changed = [
                key
                for key, digest in _build_inputs(baked=True).items()
                if host.get(key) != digest
            ]
            if changed:
                print(
                    "Rebuild/recreate required: "
                    + ", ".join(changed)
                    + ". A reload cannot apply these changes."
                )
        instance = options.instance or os.getenv("FISHIE_BOT_INSTANCE") or "new"
        success, message = _request(instance, args)
        print("".join(c for c in message if c.isprintable() or c in "\n\t"))
        return 0 if success else 1
    except (OSError, ValueError) as error:
        print(f"fishctl: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
