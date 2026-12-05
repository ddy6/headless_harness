"""Local WebSocket framing and kernel enrollment for a single Codex terminal."""

import base64
import hashlib
import json
import select
import socket
import struct
import sys
import threading
import time

MAX_MESSAGE = 8 * 1024 * 1024
_MAX_HEADERS = 16 * 1024
_WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_WRITE_SECONDS = 3


class WireError(Exception):
    """Malformed or disconnected local wire."""


def supported() -> bool:
    return hasattr(socket, "AF_UNIX") and (
        sys.platform == "darwin" or (sys.platform == "linux" and hasattr(socket, "SO_PEERCRED"))
    )


def peer_pid(sock: socket.socket) -> int:
    if sys.platform == "darwin":
        # Darwin sys/un.h exposes SOL_LOCAL=0 and LOCAL_PEERPID=0x002.
        return struct.unpack("i", sock.getsockopt(0, 0x002, struct.calcsize("i")))[0]
    if sys.platform == "linux":
        return struct.unpack(
            "iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        )[0]
    raise WireError("kernel peer PID is unavailable")


def encode(message: dict) -> bytes:
    try:
        payload = json.dumps(message, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        raise WireError("invalid JSON message") from None
    if len(payload) > MAX_MESSAGE:
        raise WireError("oversize JSON message")
    return payload.encode("ascii")


def decode(payload: bytes) -> dict:
    try:
        message = json.loads(payload.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise WireError("invalid JSON message") from None
    if not isinstance(message, dict):
        raise WireError("expected a JSON message object")
    return message


class WebSocket:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buffer = bytearray()
        self.write_lock = threading.Lock()

    def upgrade(self, *, timeout=8):
        deadline = time.monotonic() + timeout
        while b"\r\n\r\n" not in self.buffer and len(self.buffer) < _MAX_HEADERS:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise TimeoutError
            self.sock.settimeout(remain)
            self._read()
        headers, separator, rest = self.buffer.partition(b"\r\n\r\n")
        if not separator or len(headers) > _MAX_HEADERS:
            raise WireError("invalid WebSocket upgrade")
        request, *lines = bytes(headers).split(b"\r\n")
        fields = {}
        for line in lines:
            key, delimiter, value = line.partition(b":")
            key = bytes(key.lower())
            if not key or not delimiter or key in fields:
                raise WireError("invalid WebSocket headers")
            fields[key] = bytes(value.strip())
        key = fields.get(b"sec-websocket-key", b"")
        try:
            valid_key = len(base64.b64decode(key, validate=True)) == 16
        except ValueError:
            valid_key = False
        if (
            request not in {b"GET /rpc HTTP/1.1", b"GET / HTTP/1.1"}
            or fields.get(b"upgrade", b"").lower() != b"websocket"
            or b"upgrade"
            not in {token.strip() for token in fields.get(b"connection", b"").lower().split(b",")}
            or fields.get(b"sec-websocket-version") != b"13"
            or not valid_key
        ):
            raise WireError("invalid WebSocket upgrade")
        accept = base64.b64encode(hashlib.sha1(key + _WS_GUID, usedforsecurity=False).digest())
        remain = deadline - time.monotonic()
        if remain <= 0:
            raise TimeoutError
        self.sock.settimeout(remain)
        self.sock.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n"
        )
        self.buffer = rest

    def _read(self):
        data = self.sock.recv(65536)
        if not data:
            raise EOFError
        self.buffer.extend(data)

    def _take(self, size: int) -> bytes:
        while len(self.buffer) < size:
            self._read()
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data

    def _frame(self, opcode: int, data: bytes):
        size = len(data)
        length = (
            bytes((size,))
            if size < 126
            else b"\x7e" + struct.pack("!H", size)
            if size < 65536
            else b"\x7f" + struct.pack("!Q", size)
        )
        with self.write_lock:
            payload = memoryview(bytes((0x80 | opcode,)) + length + data)
            deadline = time.monotonic() + _WRITE_SECONDS
            while payload:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([], [self.sock], [], remaining)[1]:
                    raise TimeoutError
                try:
                    sent = self.sock.send(payload, socket.MSG_DONTWAIT)
                except BlockingIOError:
                    continue
                if sent <= 0:
                    raise BrokenPipeError
                payload = payload[sent:]

    def send(self, message: dict):
        self._frame(1, encode(message))

    def receive(self) -> dict:
        data = None
        while True:
            first, second = self._take(2)
            final, opcode, size = bool(first & 0x80), first & 0x0F, second & 0x7F
            if first & 0x70 or not second & 0x80 or opcode not in (0, 1, 8, 9, 10):
                raise WireError("unsupported WebSocket frame")
            if opcode >= 8 and (not final or size > 125):
                raise WireError("invalid WebSocket control frame")
            if size >= 126:
                extended = int.from_bytes(self._take(2 if size == 126 else 8), "big")
                if extended < (126 if size == 126 else 65536):
                    raise WireError("invalid WebSocket frame length")
                size = extended
            if size > MAX_MESSAGE or (data is not None and len(data) + size > MAX_MESSAGE):
                raise WireError("oversize WebSocket frame")
            key = self._take(4)
            payload = bytes(byte ^ key[index % 4] for index, byte in enumerate(self._take(size)))
            if opcode == 8:
                try:
                    self._frame(8, payload)
                except OSError:
                    pass
                raise EOFError
            if opcode == 9:
                self._frame(10, payload)
            if opcode >= 8:
                continue
            if (opcode == 1) != (data is None):
                raise WireError("invalid WebSocket continuation")
            if final and data is None:
                return decode(payload)
            if data is None:
                data = bytearray()
            data.extend(payload)
            if final:
                return decode(data)
