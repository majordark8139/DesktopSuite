"""
src.wallpaper.ipc
=================
Lightweight IPC client for the mpv JSON IPC server.

On POSIX (Linux Mint), the daemon exposes a Unix domain socket at
``/tmp/mpv-livewal.sock``. On Windows, named pipes (``\\\\.\\pipe\\...``)
are also supported transparently.

This module replaces the ``socat`` one-liners from ``daemon_current.sh``::

    echo '{ "command": ["set_property", "pause", true] }' | socat - "$SOCK"

with a proper Python client that:

* Opens a **fresh connection per command** (stateless, just like socat) so
  a dead socket never blocks the rest of the app.
* Applies a short connect/read timeout so the caller is never blocked more
  than ``timeout`` seconds.
* Swallows all socket-level errors and returns ``None`` / ``False`` instead
  of raising, making it safe to call even when mpv is not running.

Reference
---------
* daemon_current.sh lines 61–63: IPC command format
* mpv JSON IPC docs: https://mpv.io/manual/master/#json-ipc
"""

from __future__ import annotations

import errno
import json
import logging
import os
import socket
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# Default path matches daemon_current.sh: SOCK="/tmp/mpv-livewal.sock"
MPV_SOCKET: str = "/tmp/mpv-livewal.sock"

# Maximum seconds to wait for a connect or response.
_TIMEOUT: float = 1.0

# Longer default timeout for synchronous framebuffer readback + PNG encoding.
_SCREENSHOT_TIMEOUT: float = 5.0

# Maximum bytes to read back per recv() call.
_RECV_SIZE: int = 4096

# Valid modes accepted by mpv's ``screenshot-to-file`` command.
_VALID_SCREENSHOT_MODES: frozenset[str] = frozenset({"window", "video", "subtitles"})

class MpvIPC:
    """
    Stateless client for mpv's JSON IPC interface.

    Every public method opens a fresh connection, sends one JSON command,
    reads the command response, then closes the connection.

    Parameters
    ----------
    socket_path:
        Path to the mpv IPC socket (or Windows named pipe).
        Defaults to ``/tmp/mpv-livewal.sock``.
    timeout:
        Default connect and read timeout in seconds.
    """

    def __init__(
        self,
        socket_path: str = MPV_SOCKET,
        timeout: float = _TIMEOUT,
    ) -> None:
        self.socket_path = socket_path
        self.timeout = timeout

    # ------------------------------------------------------------------
    # Core send / receive
    # ------------------------------------------------------------------

    def send_command(
        self,
        cmd_list: list[Any],
        timeout: float | None = None,
    ) -> dict | None:
        """
        Send a JSON IPC command and return the parsed response dict.

        Parameters
        ----------
        cmd_list:
            The value of the ``"command"`` key, e.g.
            ``["set_property", "pause", True]``.
        timeout:
            Optional per-command timeout override in seconds.

        Returns
        -------
        dict
            The parsed mpv JSON response, or ``None`` on any error
            (socket missing, timeout, decode error, …).
        """
        payload = json.dumps({"command": cmd_list}) + "\n"
        return self._send_raw(payload.encode("utf-8"), timeout=timeout)

    def _send_raw(
        self,
        data: bytes,
        timeout: float | None = None,
    ) -> dict | None:
        """Open a fresh IPC connection, write *data*, and read the reply JSON."""
        eff_timeout = self.timeout if timeout is None else float(timeout)

        if sys.platform == "win32" and self.socket_path.startswith("\\\\.\\pipe\\"):
            return self._send_raw_win_pipe(data)

        if not os.path.exists(self.socket_path):
            log.debug("IPC socket not found: %s", self.socket_path)
            return None

        if not hasattr(socket, "AF_UNIX"):
            log.debug("AF_UNIX not available on this platform")
            return None

        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(eff_timeout)
            try:
                sock.connect(self.socket_path)
                sock.sendall(data)
                return self._read_response_from_socket(sock)
            finally:
                sock.close()
        except OSError as exc:
            # ECONNREFUSED  → mpv just died
            # ENOENT        → socket deleted between our check and connect
            # timeout       → mpv frozen / busy
            if exc.errno not in (errno.ECONNREFUSED, errno.ENOENT, None):
                log.warning("IPC send error (%s): %s", type(exc).__name__, exc)
            return None

    def _read_response_from_socket(self, sock: socket.socket) -> dict | None:
        """
        Read newline-delimited JSON objects from *sock*, skipping any async
        mpv ``event`` notifications until the command response arrives.
        """
        buf = b""
        first_valid: dict | None = None
        for _ in range(32):
            while b"\n" not in buf:
                chunk = sock.recv(_RECV_SIZE)
                if not chunk:
                    break
                buf += chunk

            if not buf:
                break

            line, _, buf = buf.partition(b"\n")
            line = line.strip()
            if not line:
                continue

            try:
                parsed = json.loads(line)
            except json.JSONDecodeError as exc:
                log.debug("IPC response parse error: %s — raw: %r", exc, line)
                return first_valid

            if isinstance(parsed, dict):
                if first_valid is None:
                    first_valid = parsed
                # Command responses always contain an "error" key; skip pure events.
                if "error" in parsed or "event" not in parsed:
                    return parsed
        return first_valid

    def _send_raw_win_pipe(self, data: bytes) -> dict | None:
        """Send one JSON command over a Windows named pipe (``\\\\.\\pipe\\...``)."""
        try:
            with open(self.socket_path, "r+b", buffering=0) as pipe:
                pipe.write(data)
                pipe.flush()
                for _ in range(32):
                    line = pipe.readline()
                    if not line:
                        return None
                    line = line.strip()
                    if not line:
                        continue
                    parsed = json.loads(line)
                    if isinstance(parsed, dict) and ("error" in parsed or "event" not in parsed):
                        return parsed
        except (OSError, json.JSONDecodeError) as exc:
            log.debug("Windows named pipe IPC error (%s): %s", self.socket_path, exc)
            return None
        return None

    # ------------------------------------------------------------------
    # Convenience wrappers (mirror daemon socat one-liners)
    # ------------------------------------------------------------------

    def pause(self) -> bool:
        """
        Tell mpv to pause playback.

        Returns ``True`` if the command was accepted (no socket error).
        """
        result = self.send_command(["set_property", "pause", True])
        return result is not None

    def resume(self) -> bool:
        """Tell mpv to resume playback."""
        result = self.send_command(["set_property", "pause", False])
        return result is not None

    def set_volume(self, val: int) -> bool:
        """
        Set mpv's volume (0–100).

        Parameters
        ----------
        val:
            Integer volume level, clamped to [0, 100].
        """
        val = max(0, min(100, int(val)))
        result = self.send_command(["set_property", "volume", val])
        return result is not None

    def set_speed(self, val: float) -> bool:
        """
        Set mpv's playback speed multiplier (0.25 – 2.0).

        Parameters
        ----------
        val:
            Speed multiplier.  Values outside [0.01, 100.0] are clamped.
        """
        val = max(0.01, min(100.0, float(val)))
        result = self.send_command(["set_property", "speed", val])
        return result is not None

    def get_property(self, name: str) -> Any:
        """
        Query a mpv property.

        Returns the ``"data"`` field of the response, or ``None`` on error.
        """
        result = self.send_command(["get_property", name])
        if result and result.get("error") == "success":
            return result.get("data")
        return None

    def screenshot_to_file(
        self,
        path: str | os.PathLike[str],
        mode: str = "window",
        timeout: float | None = None,
    ) -> bool:
        """
        Capture the currently rendered mpv frame to *path* via
        ``screenshot-to-file``.

        Using ``mode="window"`` (the default) preserves mpv's exact panscan,
        aspect-fill crop, and monitor scaling so generated depth masks align
        1:1 with the live wallpaper.

        Parameters
        ----------
        path:
            Destination image path (e.g. ``/tmp/mpv_frame.png``). Parent
            directories are created automatically if missing.
        mode:
            mpv screenshot mode: ``"window"``, ``"video"``, or ``"subtitles"``.
        timeout:
            Optional IPC timeout in seconds (defaults to at least 5.0 s).

        Returns
        -------
        bool
            ``True`` if mpv acknowledged ``"error": "success"``.
        """
        clean_mode = (mode or "window").strip().lower()
        if clean_mode not in _VALID_SCREENSHOT_MODES:
            raise ValueError(
                f"Unsupported mpv screenshot mode {mode!r}; "
                f"expected one of {sorted(_VALID_SCREENSHOT_MODES)}"
            )

        dest = Path(os.path.abspath(os.fspath(path)))
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.warning("screenshot_to_file: could not create dir %s: %s", dest.parent, exc)
            return False

        eff_timeout = max(self.timeout, _SCREENSHOT_TIMEOUT) if timeout is None else float(timeout)
        result = self.send_command(
            ["screenshot-to-file", str(dest), clean_mode],
            timeout=eff_timeout,
        )
        ok = result is not None and result.get("error") == "success"
        if not ok:
            log.debug("screenshot_to_file(%s, mode=%s) failed: %r", dest, clean_mode, result)
        return ok

    def is_alive(self) -> bool:
        """
        Return ``True`` if the mpv socket exists *and* responds to a ping.

        A socket file can linger on disk after an unclean shutdown; this
        method distinguishes a real live mpv from a stale socket file.
        """
        if not (sys.platform == "win32" and self.socket_path.startswith("\\\\.\\pipe\\")):
            if not os.path.exists(self.socket_path):
                return False
        # Use get_property "pid" as a lightweight ping — mpv always responds.
        result = self.send_command(["get_property", "pid"])
        return result is not None and result.get("error") == "success"

    def __repr__(self) -> str:  # pragma: no cover
        return f"MpvIPC(socket={self.socket_path!r}, timeout={self.timeout})"
