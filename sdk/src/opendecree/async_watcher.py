"""Asynchronous ConfigWatcher for live configuration subscriptions.

The async watcher subscribes to config changes via gRPC server-streaming
using asyncio. Registered fields are updated atomically and can be read
at any time via the .value property.

Usage::

    async with AsyncConfigClient("localhost:9090", subject="myapp") as client:
        async with client.watch("tenant-id") as watcher:
            fee = watcher.field("payments.fee", float, default=0.01)
            if fee:
                print(f"Current fee: {fee.value}")

            async for change in fee.changes():
                print(f"{change.old_value} -> {change.new_value}")
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from collections import deque
from collections.abc import AsyncIterator, Callable
from typing import Any, TypeVar

import grpc.aio

from opendecree._convert import typed_value_to_string
from opendecree._stubs import process_get_all_response
from opendecree._watcher_base import (
    _RECONNECT_INITIAL,
    _RECONNECT_MAX,
    _RECONNECT_MULTIPLIER,
    _RETRYABLE_CODES,
    _resume_version,
    _WatchedFieldBase,
)
from opendecree.types import Change

logger = logging.getLogger("opendecree.async_watcher")

_CONTROL_CHARS_RE = re.compile(r"[^\x20-\x7E]")

_DEFAULT_MAX_QUEUE_SIZE = 1024

T = TypeVar("T")


class AsyncWatchedField(_WatchedFieldBase[T]):
    """A live configuration field with a typed value (async variant).

    Updated automatically by the watcher's asyncio task.
    """

    def __init__(
        self,
        path: str,
        type_: type[T],
        default: T,
        *,
        on_callback_error: Callable[[Exception], None] | None = None,
        max_queue_size: int = _DEFAULT_MAX_QUEUE_SIZE,
    ) -> None:
        super().__init__(path, type_, default, on_callback_error=on_callback_error)
        self._max_queue_size = max_queue_size
        self._dropped_changes = 0
        # _change_queue is a deque used as a bounded FIFO. _queue_event gates
        # the async changes() iterator when the deque is empty.
        self._change_queue: deque[Change | None] = deque()
        self._queue_event = asyncio.Event()

    @property
    def value(self) -> T:
        """The current value — always fresh."""
        return self._value

    @property
    def dropped_changes(self) -> int:
        """Number of changes dropped because the queue was full."""
        return self._dropped_changes

    def __repr__(self) -> str:
        return f"AsyncWatchedField({self._path!r}, value={self._value!r})"

    async def changes(self) -> AsyncIterator[Change]:
        """Async iterator that yields Change events for this field.

        Yields Change objects until the watcher is stopped.
        """
        while True:
            await self._queue_event.wait()
            if not self._change_queue:
                # Spurious wake — clear and re-wait.
                self._queue_event.clear()
                continue
            change = self._change_queue.popleft()
            if not self._change_queue:
                self._queue_event.clear()
            if change is None:  # sentinel
                return
            yield change

    def _update(self, raw_value: str | None, change: Change) -> None:
        """Update the field value from a raw string. Called by the watcher task."""
        old, new = self._apply_raw(raw_value)
        self._fire_callbacks(old, new)
        if len(self._change_queue) >= self._max_queue_size:
            self._change_queue.popleft()
            self._dropped_changes += 1
            logger.warning(
                "AsyncWatchedField %r: change queue full (max=%d), oldest entry dropped "
                "(total dropped: %d)",
                self._path,
                self._max_queue_size,
                self._dropped_changes,
            )
        self._change_queue.append(change)
        self._queue_event.set()

    def _load_initial(self, raw_value: str) -> None:
        """Set initial value from snapshot. No callbacks fired."""
        self._apply_raw(raw_value)

    def _stop(self) -> None:
        """Signal the changes() iterator to stop."""
        self._change_queue.append(None)
        self._queue_event.set()


class AsyncConfigWatcher:
    """Watches a tenant's configuration for live changes (async variant).

    Created via async_client.watch(). Use as an async context manager —
    auto-starts on enter, auto-stops on exit.
    """

    def __init__(
        self,
        stub: Any,
        pb2: Any,
        tenant_id: str,
        timeout: float,
        metadata: list[tuple[str, str]] | None = None,
    ) -> None:
        self._stub = stub
        self._pb2 = pb2
        self._tenant_id = tenant_id
        self._timeout = timeout
        self._start_version: int | None = None
        self._metadata: list[tuple[str, str]] = metadata or []
        self._fields: dict[str, AsyncWatchedField] = {}  # type: ignore[type-arg]
        self._task: asyncio.Task | None = None  # type: ignore[type-arg]
        self._stopped = False

    def field(
        self,
        path: str,
        type_: type[T],
        *,
        default: T,
        on_callback_error: Callable[[Exception], None] | None = None,
        max_queue_size: int = _DEFAULT_MAX_QUEUE_SIZE,
    ) -> AsyncWatchedField[T]:
        """Register a field to watch.

        Must be called before the watcher is started (before __aenter__).

        Args:
            path: Dot-separated field path (e.g., "payments.fee").
            type_: Python type to convert values to (str, int, float, bool, timedelta).
            default: Default value when the field is null or not set.
            on_callback_error: Optional hook called with the exception when an
                on_change callback raises. If not set, the exception is logged.
                The hook may re-raise to terminate the watcher's background task.
            max_queue_size: Maximum number of unread changes buffered. When the
                queue is full, the oldest entry is dropped and ``dropped_changes``
                is incremented. Default: 1024.

        Returns:
            An AsyncWatchedField that tracks the live value.
        """
        if self._task is not None:
            raise RuntimeError("Cannot register fields after watcher has started")
        watched = AsyncWatchedField(
            path, type_, default, on_callback_error=on_callback_error, max_queue_size=max_queue_size
        )
        self._fields[path] = watched
        return watched

    async def start(self) -> None:
        """Start watching — loads initial snapshot and subscribes to changes."""
        if self._task is not None:
            raise RuntimeError("Watcher already started")

        await self._load_snapshot()
        self._stopped = False
        safe_id = _CONTROL_CHARS_RE.sub("", self._tenant_id)
        self._task = asyncio.create_task(self._subscribe_loop(), name=f"decree-watcher-{safe_id}")

    async def stop(self) -> None:
        """Stop watching and cancel the background task."""
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        for f in self._fields.values():
            f._stop()

    async def __aenter__(self) -> AsyncConfigWatcher:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    async def _load_snapshot(self, *, reload: bool = False) -> None:
        """Load the current config values.

        With reload=True, a value that differs from the current one is a change
        that the stream did not deliver, so it is reported like any other change.
        """
        resp = await self._stub.GetConfig(
            self._pb2.GetConfigRequest(tenant_id=self._tenant_id),
            timeout=self._timeout,
            metadata=self._metadata,
        )
        all_values = process_get_all_response(resp)
        version = resp.config.version
        self._start_version = _resume_version(version)
        for path, watched in self._fields.items():
            raw = all_values.get(path)
            if not reload:
                if raw is not None:
                    watched._load_initial(raw)
            elif raw != watched._raw:
                watched._update(
                    raw,
                    Change(field_path=path, old_value=watched._raw, new_value=raw, version=version),
                )

    async def _subscribe_loop(self) -> None:
        """Background task: subscribe to changes with auto-reconnect."""
        backoff = _RECONNECT_INITIAL
        field_paths = list(self._fields.keys())
        reconnecting = False

        while not self._stopped:
            try:
                if reconnecting:
                    await self._load_snapshot(reload=True)
                reconnecting = True
                stream = self._stub.Subscribe(
                    self._pb2.SubscribeRequest(
                        tenant_id=self._tenant_id,
                        field_paths=field_paths,
                        start_version=self._start_version,
                    ),
                    metadata=self._metadata,
                )
                backoff = _RECONNECT_INITIAL

                async for response in stream:
                    if self._stopped:
                        return
                    self._process_change(response.change)

                # Stream ended normally (server closed) — reconnect with backoff.
                if not self._stopped:
                    jitter = random.uniform(0.5, 1.5)
                    await asyncio.sleep(backoff * jitter)
                    backoff = min(backoff * _RECONNECT_MULTIPLIER, _RECONNECT_MAX)
                    continue

            except grpc.aio.AioRpcError as e:
                if self._stopped:
                    return
                code = e.code()
                if code in _RETRYABLE_CODES:
                    jitter = random.uniform(0.5, 1.5)
                    sleep_time = backoff * jitter
                    logger.warning(
                        "Subscription lost (code=%s), reconnecting in %.1fs",
                        code,
                        sleep_time,
                    )
                    await asyncio.sleep(sleep_time)
                    backoff = min(backoff * _RECONNECT_MULTIPLIER, _RECONNECT_MAX)
                else:
                    logger.error("Subscription failed with non-retryable error: %s", e)
                    return
            except asyncio.CancelledError:
                return

    def _process_change(self, change: Any) -> None:
        """Process a single ConfigChange from the stream."""
        field_path = change.field_path
        watched = self._fields.get(field_path)
        if watched is None:
            return

        # Replayed changes come without the old value.
        old_raw = (
            typed_value_to_string(change.old_value)
            if change.HasField("old_value")
            else watched._raw
        )
        new_raw = typed_value_to_string(change.new_value) if change.HasField("new_value") else None

        sdk_change = Change(
            field_path=field_path,
            old_value=old_raw,
            new_value=new_raw,
            version=change.version,
            changed_by=change.changed_by,
        )
        watched._update(new_raw, sdk_change)
