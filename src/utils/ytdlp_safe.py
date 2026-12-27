"""Run yt-dlp with public-network validation for every HTTP request.

yt-dlp follows extractor, manifest, and CDN redirects inside its own process,
outside the aiohttp checks used by the bot.  This entry point keeps yt-dlp's
normal CLI intact while validating each request and manually following
redirects so a supported source cannot turn into an SSRF primitive.
"""

from __future__ import annotations

import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .ffmpeg import restricted_inputs
from .network import REDIRECT_STATUSES, is_public_address, validate_public_url_sync

_MAX_REDIRECTS = 5


def _configured_pot_provider() -> tuple[str, str, int] | None:
    """Return the exact host/port allowed for the local PO-token provider.

    The provider is an operator-managed sidecar, so it intentionally runs on
    a private Docker address.  All other yt-dlp requests remain restricted to
    public addresses by the normal SSRF guard.
    """

    raw_url = os.environ.get("FISHIE_YOUTUBE_POT_PROVIDER_URL", "").strip()
    if not raw_url:
        return None
    try:
        parsed = urllib.parse.urlsplit(raw_url)
        port = parsed.port
    except ValueError:
        return None
    hostname = (parsed.hostname or "").casefold().rstrip(".")
    if (
        parsed.scheme.casefold() not in {"http", "https"}
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    return (
        parsed.scheme.casefold(),
        hostname,
        port or (443 if parsed.scheme.casefold() == "https" else 80),
    )


_POT_PROVIDER = _configured_pot_provider()


def _is_pot_provider_url(url: str) -> bool:
    if _POT_PROVIDER is None:
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    # Credentials must never be accepted by the provider exception.  The
    # configured provider URL rejects them too, but a user-controlled URL can
    # otherwise compare equal by hostname and port and bypass that check.
    if parsed.username is not None or parsed.password is not None:
        return False
    hostname = (parsed.hostname or "").casefold().rstrip(".")
    return (
        parsed.scheme.casefold(),
        hostname,
        port or (443 if parsed.scheme.casefold() == "https" else 80),
    ) == _POT_PROVIDER


def _is_pot_provider_host(hostname: object, port: object = None) -> bool:
    if _POT_PROVIDER is None or not isinstance(hostname, str):
        return False
    if hostname.casefold().rstrip(".") != _POT_PROVIDER[1]:
        return False
    return port is None or str(port) == str(_POT_PROVIDER[2])


def _guard_url(url: str, *, allow_provider: bool = False) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as error:
        raise urllib.error.URLError("Invalid URL") from error
    if parsed.scheme.casefold() not in {"http", "https"}:
        raise urllib.error.URLError("Only public HTTP(S) URLs are allowed")
    if allow_provider and _is_pot_provider_url(url):
        return url
    try:
        return validate_public_url_sync(url)
    except ValueError as error:
        raise urllib.error.URLError(str(error)) from error


def _guard_getaddrinfo(original: Callable[..., Any]) -> Callable[..., Any]:
    """Reject private DNS answers used by Python HTTP handlers."""

    def guarded(*args: Any, **kwargs: Any) -> Any:
        hostname = args[0] if args else kwargs.get("host")
        port = args[1] if len(args) > 1 else kwargs.get("port")
        if _is_pot_provider_host(hostname, port):
            return original(*args, **kwargs)
        results = original(*args, **kwargs)
        addresses = {str(item[4][0]) for item in results if len(item) > 4}
        if any(not is_public_address(address) for address in addresses):
            raise socket.gaierror("private and local network addresses are not allowed")
        return results

    return guarded


def _guard_session_request(original: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a requests-compatible session and validate redirects manually."""

    def guarded(self: Any, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        allow_redirects = kwargs.get("allow_redirects", True)
        current = str(url)
        allow_provider = _is_pot_provider_url(current)
        if allow_redirects is False:
            _guard_url(current, allow_provider=allow_provider)
            return original(self, method, url, *args, **kwargs)

        kwargs["allow_redirects"] = False
        response = None
        for _ in range(_MAX_REDIRECTS + 1):
            # A provider exception is scoped to a request chain that started
            # at the configured provider.  In particular, a public URL may
            # not redirect into the private provider service.
            allow_provider = _is_pot_provider_url(current)
            _guard_url(current, allow_provider=allow_provider)
            response = original(self, method, current, *args, **kwargs)
            if getattr(response, "status_code", 0) not in REDIRECT_STATUSES:
                return response
            location = getattr(response, "headers", {}).get("Location")
            if not location:
                return response
            try:
                next_url = urllib.parse.urljoin(current, location)
                _guard_url(next_url, allow_provider=allow_provider)
            except (TypeError, ValueError, urllib.error.URLError):
                response.close()
                raise
            response.close()
            current = next_url

        # Return the final response rather than following an unbounded chain.
        # yt-dlp will report the non-2xx response normally.
        return response

    return guarded


def _instagram_minimum_age(body: bytes) -> int | None:
    """Only treat an Instagram gate as age-related when it names a minimum."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("message") != "geoblock_required":
        return None
    title = data.get("title")
    if not isinstance(title, str):
        return None
    match = re.search(
        r"\bpeople under ([1-9][0-9]?) (?:can['’]t|cannot) (?:see|view)\b",
        title,
        re.IGNORECASE,
    )
    return int(match[1]) if match else None


def _install_guards() -> None:
    if getattr(_install_guards, "installed", False):
        return
    _install_guards.installed = True  # type: ignore[attr-defined]

    socket.getaddrinfo = _guard_getaddrinfo(socket.getaddrinfo)  # type: ignore[assignment]

    try:
        import yt_dlp.postprocessor.ffmpeg as ffmpeg
        from yt_dlp import YoutubeDL
        from yt_dlp.downloader.external import FFmpegFD
        from yt_dlp.networking.exceptions import HTTPError, RequestError
        from yt_dlp.utils import DownloadError

        # Native downloads go through guarded_urlopen. External FFmpeg
        # downloads (including automatic HLS fallbacks) do not.
        def refuse_external_download(*args: Any, **kwargs: Any) -> None:
            raise DownloadError("This stream requires an unsupported external downloader.")

        FFmpegFD.real_download = refuse_external_download  # type: ignore[method-assign]

        class OfflineDecoder(ffmpeg.Popen):
            def __init__(self, command: list[str], *args: Any, **kwargs: Any) -> None:
                super().__init__(restricted_inputs(command), *args, **kwargs)

        ffmpeg.Popen = OfflineDecoder

        original_urlopen = YoutubeDL.urlopen

        def guarded_urlopen(self: Any, request: Any) -> Any:
            url = request if isinstance(request, str) else getattr(request, "url", "")
            if url:
                url = str(url)
                _guard_url(url, allow_provider=_is_pot_provider_url(url))
            if not url or "/api/v1/media/" not in url:
                return original_urlopen(self, request)
            source = urllib.parse.urlsplit(url)
            if (
                source.hostname not in {"www.instagram.com", "i.instagram.com"}
                or not source.path.startswith("/api/v1/media/")
                or not source.path.endswith("/info/")
            ):
                return original_urlopen(self, request)

            try:
                response = original_urlopen(self, request)
            except HTTPError as exc:
                # yt-dlp discards the reason in Instagram's error JSON. Pass
                # only the numeric age to Fishie, never the body or session ID.
                if exc.status in {400, 403}:
                    try:
                        age = _instagram_minimum_age(exc.response.read(16 * 1024))
                    except (RequestError, OSError):
                        age = None
                    if age is not None:
                        self.report_warning(f"Instagram minimum age: {age}")
                raise

            # Instagram can redirect to a 200 HTML account page instead of
            # media JSON. yt-dlp otherwise only reports a JSON parsing error.
            target = urllib.parse.urlsplit(getattr(response, "url", ""))
            if target.hostname in {
                "www.instagram.com",
                "instagram.com",
                "i.instagram.com",
            }:
                if target.path.rstrip("/") == "/accounts/suspended":
                    self.report_warning("Instagram account suspended")
                elif target.path == "/" or target.path.startswith("/accounts/login"):
                    self.report_warning("Instagram media request redirected to login")
            return response

        YoutubeDL.urlopen = guarded_urlopen  # type: ignore[method-assign]

        from yt_dlp.networking._urllib import RedirectHandler

        original_redirect = RedirectHandler.redirect_request

        def guarded_redirect(
            self: Any,
            request: Any,
            fp: Any,
            code: int,
            msg: str,
            headers: Any,
            newurl: str,
        ) -> Any:
            get_full_url = getattr(request, "get_full_url", None)
            if callable(get_full_url):
                source_url = str(get_full_url())
            else:
                source_url = str(getattr(request, "full_url", ""))
            _guard_url(
                str(newurl),
                allow_provider=_is_pot_provider_url(source_url),
            )
            return original_redirect(self, request, fp, code, msg, headers, newurl)

        RedirectHandler.redirect_request = guarded_redirect  # type: ignore[method-assign]
    except ImportError as error:
        raise RuntimeError("The required yt-dlp network guards are unavailable.") from error

    try:
        import requests

        requests.sessions.Session.request = _guard_session_request(  # type: ignore[method-assign]
            requests.sessions.Session.request
        )
    except ImportError:
        pass

    try:
        from curl_cffi import requests as curl_requests

        curl_requests.Session.request = _guard_session_request(  # type: ignore[method-assign]
            curl_requests.Session.request
        )
    except ImportError:
        pass


def main() -> None:
    import sys

    _install_guards()
    from yt_dlp import main as yt_dlp_main

    yt_dlp_main(["--ignore-config", "--downloader", "native", *sys.argv[1:]])


if __name__ == "__main__":
    main()
