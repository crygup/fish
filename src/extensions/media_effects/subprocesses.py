"""Consistent subprocess helpers for media probing and rendering."""

from __future__ import annotations

import json
import logging
import subprocess
from typing import Any

from utils.ffmpeg import restricted_inputs


def run_media_command(
    command: list[str],
    *,
    timeout: int,
    check: bool = True,
    text: bool = False,
    input_data: bytes | None = None,
    timeout_message: str,
    failure_prefix: str,
) -> subprocess.CompletedProcess[Any]:
    """Run a media subprocess and expose a concise, user-safe error."""

    try:
        return subprocess.run(
            restricted_inputs(command),
            input=input_data,
            capture_output=True,
            timeout=timeout,
            check=check,
            text=text,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(timeout_message) from error
    except subprocess.CalledProcessError as error:
        # stderr can include paths, signed URLs and attacker-controlled metadata.
        logging.getLogger(__name__).warning(
            "%s (exit %s)", failure_prefix, error.returncode
        )
        raise ValueError(f"{failure_prefix}.") from None


def probe_media_json(
    path: str,
    *,
    show_entries: str,
    select_streams: str | None = None,
    timeout: int = 15,
    check: bool = True,
) -> dict[str, Any]:
    """Return validated JSON output from ffprobe for a local media file."""

    command = ["ffprobe", "-v", "error"]
    if select_streams:
        command.extend(["-select_streams", select_streams])
    command.extend(["-show_entries", show_entries, "-of", "json", path])
    result = run_media_command(
        command,
        timeout=timeout,
        check=check,
        text=True,
        timeout_message="That file took too long to inspect.",
        failure_prefix="Could not inspect that media",
    )
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as error:
        raise ValueError("Could not inspect that media file.") from error
    if not isinstance(payload, dict):
        raise ValueError("Could not inspect that media file.")
    return payload
