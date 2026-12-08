"""Bounded, session-local confirmations shared by the browser and stdio transports."""

import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from .store import StateConflict


@dataclass
class _Entry:
    target: tuple[str, str]
    operation: object
    expires_at: float | None
    progress: object
    unresolved: object
    state: str = "new"
    receipt: object = None


class Confirmations:
    def __init__(self, *, clock=time.monotonic):
        self._entries = OrderedDict()
        self._lock = threading.Lock()
        self._clock = clock

    def offer(self, target, operation, *, expires_in=None, progress=None, unresolved=None):
        with self._lock:
            if len(self._entries) >= 64:
                removable = next(
                    (key for key, item in self._entries.items() if item.state != "running"), None
                )
                if removable is None:
                    raise StateConflict("Other confirmations are in progress.")
                del self._entries[removable]
            token = secrets.token_urlsafe(24)
            self._entries[token] = _Entry(
                target,
                operation,
                self._clock() + expires_in if expires_in is not None else None,
                progress,
                unresolved,
            )
            return token

    def perform(self, token, *, target=None):
        with self._lock:
            item = self._entries.get(token)
            if item and item.state == "new" and item.expires_at is not None:
                if self._clock() >= item.expires_at:
                    del self._entries[token]
                    item = None
            if item is None or (target is not None and item.target != target):
                raise StateConflict(
                    "This confirmation is unavailable. Review the current team before requesting another action."
                )
            if item.state == "finished":
                return item.receipt
            if item.state == "running":
                if item.progress is None:
                    raise StateConflict("This action is already in progress.")
                return item.progress
            item.state = "running"
            operation, item.operation = item.operation, None
        receipt = item.unresolved
        try:
            receipt = operation()
        except Exception:
            if item.unresolved is None:
                raise
        finally:
            with self._lock:
                item.state = "finished"
                item.receipt = receipt
        return receipt
