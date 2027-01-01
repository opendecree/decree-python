"""Shared base class for WatchedField and AsyncWatchedField."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Generic, TypeVar

import grpc

from opendecree._convert import convert_value
from opendecree.errors import TypeMismatchError

T = TypeVar("T")

_logger = logging.getLogger("opendecree.watcher")

_RECONNECT_INITIAL = 1.0
_RECONNECT_MAX = 30.0
_RECONNECT_MULTIPLIER = 2.0

# DEADLINE_EXCEEDED comes from the snapshot, which is reloaded on reconnect.
_RETRYABLE_CODES = (
    grpc.StatusCode.UNAVAILABLE,
    grpc.StatusCode.INTERNAL,
    grpc.StatusCode.DEADLINE_EXCEEDED,
)


def _resume_version(snapshot_version: int) -> int | None:
    """Return the version from which Subscribe must replay changes.

    Without it, a change made after the snapshot and before the stream opens is
    missed. The server rejects a start version for a tenant that has no config
    yet, which has version 0.
    """
    return snapshot_version + 1 if snapshot_version > 0 else None


class _WatchedFieldBase(Generic[T]):
    """Common state and helpers shared by WatchedField and AsyncWatchedField."""

    def __init__(
        self,
        path: str,
        type_: type[T],
        default: T,
        *,
        on_callback_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self._path = path
        self._type = type_
        self._default = default
        self._value: T = default
        self._is_set = False
        self._raw: str | None = None  # last raw value received from the server
        self._callbacks: list[Callable[[T, T], None]] = []
        self._on_callback_error = on_callback_error

    @property
    def path(self) -> str:
        """The field path this value tracks."""
        return self._path

    def on_change(self, fn: Callable[[T, T], None]) -> Callable[[T, T], None]:
        """Register a callback for value changes. Can be used as a decorator.

        The callback receives (old_value, new_value).
        """
        self._callbacks.append(fn)
        return fn

    def __bool__(self) -> bool:
        """Truthy based on the current value. False for False, 0, '', None."""
        return bool(self._value)

    def _apply_raw(self, raw_value: str | None) -> tuple[T, T]:
        """Set _value/_is_set from a raw string. Returns (old, new). Caller must lock if needed."""
        old = self._value
        self._raw = raw_value
        if raw_value is not None:
            try:
                self._value = convert_value(raw_value, self._type)  # type: ignore[assignment]
                self._is_set = True
            except TypeMismatchError:
                _logger.warning(
                    "Type mismatch for field %r: cannot convert %r to %s, using default",
                    self._path,
                    raw_value,
                    self._type.__name__,
                )
                self._value = self._default
                self._is_set = False
        else:
            self._value = self._default
            self._is_set = False
        return old, self._value

    def _fire_callbacks(self, old: T, new: T) -> None:
        """Invoke registered callbacks when the value changes."""
        if old != new:
            for cb in self._callbacks:
                try:
                    cb(old, new)
                except Exception as exc:
                    if self._on_callback_error is not None:
                        self._on_callback_error(exc)
                    else:
                        _logger.exception("Error in on_change callback for %s", self._path)
