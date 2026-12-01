"""TCP client that talks to the Plygon ZBrush MCP listener."""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("PlygonZBrushMCP")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9880
MAX_BUFFER_BYTES = 4 * 1024 * 1024

REFUSED_MESSAGE = (
    "Could not connect to ZBrush on {host}:{port} (connection refused). "
    "Cursor already spawned the MCP process. The ZBrush listener is not running. "
    "Open full ZBrush 2026 or newer, point ZBRUSH_PLUGIN_PATH at the folder that "
    "contains plygon_zbrush_mcp.py, restart ZBrush, and confirm the console says "
    "listening on {host}:{port}. If the console says the Windows timer was not "
    "installed, click ZScript > Plygon MCP > Serve. "
    "A green row in Cursor's MCP settings is not enough. "
    "Ping from a local Agent chat, not a Cloud Agent."
)

TIMEOUT_MESSAGE = (
    "Timeout waiting for ZBrush after connecting to {host}:{port}. "
    "A modal note or popup blocks the bridge until it is dismissed. "
    "A long DynaMesh, ZRemesher, import, or export can make ZBrush show "
    "Not Responding until that call returns. "
    "If the console said the Windows timer was not installed, click "
    "ZScript > Plygon MCP > Serve and leave that loop running. "
    "Do not ping from a Cloud Agent."
)

_state_lock = threading.Lock()


def resolve_loopback_host(host: str) -> str:
    """Windows 'localhost' can be IPv6 (::1) while the listener binds IPv4."""
    if host in {"localhost", "::1", ""}:
        return "127.0.0.1"
    return host


def encode_message(obj: Any) -> bytes:
    """Serialize one JSON value with a newline frame."""
    return (json.dumps(obj, default=str) + "\n").encode("utf-8")


def extract_json_objects(buffer: bytes) -> Tuple[List[Any], bytes]:
    """Pull every complete JSON value off the front of *buffer*.

    Cursor agents often fire several MCP tools at once. Those requests (and
    the listener's replies) can arrive concatenated in a single TCP packet.
    ``json.loads`` then raises Extra data; ``JSONDecoder.raw_decode`` does not.
    Incomplete UTF-8 or incomplete JSON stays in the leftover bytes.
    """
    objects: List[Any] = []
    rest = buffer
    while True:
        obj, rest = extract_one_json(rest)
        if obj is None:
            return objects, rest
        objects.append(obj)


def extract_one_json(buffer: bytes) -> Tuple[Optional[Any], bytes]:
    """Return the first complete JSON value and leftover bytes."""
    try:
        text = buffer.decode("utf-8")
    except UnicodeDecodeError:
        return None, buffer

    decoder = json.JSONDecoder()
    idx = 0
    length = len(text)
    while idx < length and text[idx].isspace():
        idx += 1
    if idx >= length:
        return None, b""
    try:
        obj, end = decoder.raw_decode(text, idx)
    except json.JSONDecodeError:
        return None, buffer
    if end <= idx:
        return None, buffer
    return obj, text[end:].encode("utf-8")


@dataclass
class ZBrushConnection:
    host: str
    port: int
    sock: Optional[socket.socket] = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _recv_buf: bytes = field(default=b"", repr=False)

    def connect(self) -> bool:
        if self.sock:
            return True
        try:
            host = resolve_loopback_host(self.host)
            self.sock = socket.create_connection((host, self.port), timeout=10)
            self._recv_buf = b""
            logger.info("Connected to ZBrush at %s:%s", host, self.port)
            return True
        except ConnectionRefusedError as e:
            logger.error("ZBrush refused the connection at %s:%s: %s", self.host, self.port, e)
            self._reset_socket()
            return False
        except (TimeoutError, socket.timeout) as e:
            logger.error("Timed out connecting to ZBrush at %s:%s: %s", self.host, self.port, e)
            self._reset_socket()
            return False
        except Exception as e:
            logger.error("Failed to connect to ZBrush: %s", e)
            self._reset_socket()
            return False

    def disconnect(self) -> None:
        self._reset_socket()

    def _reset_socket(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        self._recv_buf = b""

    def receive_full_response(self, sock: socket.socket, buffer_size: int = 8192) -> Dict[str, Any]:
        sock.settimeout(180.0)
        saw_data = bool(self._recv_buf)

        while True:
            obj, self._recv_buf = extract_one_json(self._recv_buf)
            if obj is not None:
                if not isinstance(obj, dict):
                    raise ValueError(f"ZBrush response was not a JSON object: {obj!r}")
                return obj
            try:
                chunk = sock.recv(buffer_size)
            except socket.timeout as e:
                if not saw_data:
                    raise TimeoutError("No data received from ZBrush") from e
                raise TimeoutError("Incomplete JSON response from ZBrush: timed out") from e
            if not chunk:
                if not saw_data:
                    raise ConnectionError("Connection closed before receiving any data")
                raise ConnectionError("Incomplete JSON response from ZBrush: connection closed")
            saw_data = True
            self._recv_buf += chunk
            if len(self._recv_buf) > MAX_BUFFER_BYTES:
                raise ConnectionError(
                    f"ZBrush response exceeded {MAX_BUFFER_BYTES} buffered bytes"
                )

    def send_command(self, command_type: str, params: Optional[Dict[str, Any]] = None) -> Any:
        with self._lock:
            return self._send_command_locked(command_type, params)

    def _send_command_locked(
        self, command_type: str, params: Optional[Dict[str, Any]] = None
    ) -> Any:
        if not self.sock and not self.connect():
            raise ConnectionError(
                REFUSED_MESSAGE.format(host=resolve_loopback_host(self.host), port=self.port)
            )

        command = {"type": command_type, "params": params or {}}
        try:
            assert self.sock is not None
            self.sock.sendall(encode_message(command))
            self.sock.settimeout(180.0)
            response = self.receive_full_response(self.sock)

            if response.get("status") == "error":
                raise RuntimeError(response.get("message", "Unknown error from ZBrush"))
            if response.get("status") != "success":
                raise ValueError(f"Malformed response from ZBrush: {response!r}")
            return response["result"] if "result" in response else {}
        except (TimeoutError, socket.timeout) as e:
            self._reset_socket()
            raise TimeoutError(
                TIMEOUT_MESSAGE.format(host=resolve_loopback_host(self.host), port=self.port)
            ) from e
        except (ConnectionError, BrokenPipeError, ConnectionResetError) as e:
            self._reset_socket()
            raise ConnectionError(f"Connection to ZBrush lost: {e}") from e
        except (RuntimeError, ValueError):
            raise
        except Exception:
            self._reset_socket()
            raise


_zbrush_connection: Optional[ZBrushConnection] = None


def get_zbrush_connection() -> ZBrushConnection:
    global _zbrush_connection

    with _state_lock:
        if _zbrush_connection is not None and _zbrush_connection.sock is not None:
            return _zbrush_connection

        host = os.getenv("ZBRUSH_HOST", DEFAULT_HOST)
        port = int(os.getenv("ZBRUSH_PORT", str(DEFAULT_PORT)))
        _zbrush_connection = ZBrushConnection(host=host, port=port)
        if not _zbrush_connection.connect():
            host = resolve_loopback_host(_zbrush_connection.host)
            port = _zbrush_connection.port
            _zbrush_connection = None
            raise ConnectionError(REFUSED_MESSAGE.format(host=host, port=port))
        return _zbrush_connection


def reset_connection() -> None:
    global _zbrush_connection
    with _state_lock:
        if _zbrush_connection:
            _zbrush_connection.disconnect()
        _zbrush_connection = None
