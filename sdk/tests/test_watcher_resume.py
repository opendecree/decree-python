"""Tests that the watchers miss no change at start or after a reconnect.

These run against a real in-process gRPC server that keeps versioned config and
replays changes from ``start_version``, like the decree server does.
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from collections.abc import Callable, Iterator
from concurrent import futures
from typing import Any

import grpc
import pytest

import opendecree
from opendecree._generated.centralconfig.v1 import (
    config_service_pb2,
    config_service_pb2_grpc,
    types_pb2,
)
from opendecree.types import Change

_CLOSE = object()


def _typed(value: str | None) -> types_pb2.TypedValue | None:
    return None if value is None else types_pb2.TypedValue(string_value=value)


class _VersionedServicer(config_service_pb2_grpc.ConfigServiceServicer):
    """A minimal copy of the server's GetConfig and Subscribe behavior."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.history: list[tuple[int, str, str | None]] = []
        self.live: queue.Queue[Any] | None = None
        self.start_versions: list[int | None] = []
        self.snapshots = 0
        # Called after a snapshot is read and before it is returned.
        self.after_snapshot: Callable[[int], None] = lambda n: None
        self.snapshot_errors: dict[int, grpc.StatusCode] = {}

    def set(self, path: str, value: str | None) -> None:
        with self.lock:
            version = len(self.history) + 1
            self.history.append((version, path, value))
            if self.live is not None:
                self.live.put((version, path, value))

    def close_stream(self) -> None:
        with self.lock:
            assert self.live is not None
            self.live.put(_CLOSE)
            self.live = None

    def GetConfig(self, request: Any, context: grpc.ServicerContext) -> Any:  # noqa: N802
        with self.lock:
            self.snapshots += 1
            n = self.snapshots
            values = {path: value for _, path, value in self.history}
            version = len(self.history)
        if n in self.snapshot_errors:
            context.abort(self.snapshot_errors[n], "snapshot failed")
        self.after_snapshot(n)
        return config_service_pb2.GetConfigResponse(
            config=types_pb2.Config(
                version=version,
                values=[
                    types_pb2.ConfigValue(field_path=p, value=_typed(v))
                    for p, v in values.items()
                    if v is not None
                ],
            )
        )

    def Subscribe(self, request: Any, context: grpc.ServicerContext) -> Iterator[Any]:  # noqa: N802
        start = request.start_version if request.HasField("start_version") else None
        with self.lock:
            self.start_versions.append(start)
            if start is not None and not self.history:
                context.abort(grpc.StatusCode.INTERNAL, "failed to determine latest version")
            replay = [h for h in self.history if start is not None and h[0] >= start]
            live: queue.Queue[Any] = queue.Queue()
            self.live = live
        context.add_callback(lambda: live.put(_CLOSE))
        yield from (self._response(h) for h in replay)
        while (item := live.get()) is not _CLOSE:
            yield self._response(item)

    def _response(self, item: tuple[int, str, str | None]) -> Any:
        version, path, value = item
        return config_service_pb2.SubscribeResponse(
            change=types_pb2.ConfigChange(
                version=version, field_path=path, new_value=_typed(value), changed_by="alice"
            )
        )


@pytest.fixture(autouse=True)
def _fast_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("opendecree.watcher._RECONNECT_INITIAL", 0.05)
    monkeypatch.setattr("opendecree.async_watcher._RECONNECT_INITIAL", 0.05)


@pytest.fixture
def server() -> Iterator[tuple[str, _VersionedServicer]]:
    servicer = _VersionedServicer()
    srv = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    config_service_pb2_grpc.add_ConfigServiceServicer_to_server(servicer, srv)
    port = srv.add_insecure_port("127.0.0.1:0")
    srv.start()
    yield f"127.0.0.1:{port}", servicer
    srv.stop(0).wait()


class _AsyncHarness:
    """Runs an AsyncConfigWatcher in a background event loop, with a sync API."""

    def __init__(self, addr: str) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()

        async def create() -> Any:
            return opendecree.AsyncConfigClient(addr)

        self._client = self._run(create())
        self.watcher = self._client.watch("t1")

    def _run(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(10)

    def start(self) -> None:
        self._run(self.watcher.start())

    def close(self) -> None:
        self._run(self.watcher.stop())
        self._run(self._client.close())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        self._loop.close()


class _SyncHarness:
    def __init__(self, addr: str) -> None:
        self._client = opendecree.ConfigClient(addr)
        self.watcher = self._client.watch("t1")

    def start(self) -> None:
        self.watcher.start()

    def close(self) -> None:
        self.watcher.stop()
        self._client.close()


@pytest.fixture(params=[_SyncHarness, _AsyncHarness], ids=["sync", "async"])
def harness(request: pytest.FixtureRequest, server: Any) -> Iterator[Any]:
    h = request.param(server[0])
    yield h
    h.close()


def _wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "condition not met within 5 seconds"
        time.sleep(0.01)


def _queued(field: Any) -> list[Change]:
    return list(field._change_queue)


def test_change_between_snapshot_and_subscribe_is_delivered(server, harness):
    _, srv = server
    srv.set("fee", "1")
    srv.after_snapshot = lambda n: srv.set("fee", "2") if n == 1 else None
    fee = harness.watcher.field("fee", str, default="")
    seen: list[tuple[str, str]] = []
    fee.on_change(lambda old, new: seen.append((old, new)))

    harness.start()
    _wait_until(lambda: fee.value == "2" and len(_queued(fee)) == 1)

    assert srv.start_versions == [2]
    assert seen == [("1", "2")]
    # The server replays changes without the old value, so the watcher adds it.
    assert _queued(fee) == [
        Change(field_path="fee", old_value="1", new_value="2", version=2, changed_by="alice")
    ]


def test_tenant_without_config_subscribes_without_start_version(server, harness):
    _, srv = server
    fee = harness.watcher.field("fee", str, default="none")

    harness.start()
    _wait_until(lambda: srv.live is not None)
    srv.set("fee", "1")
    _wait_until(lambda: fee.value == "1")

    assert srv.start_versions == [None]


def test_changes_while_disconnected_are_reported_after_reconnect(server, harness):
    _, srv = server
    srv.set("fee", "1")
    srv.set("gone", "x")
    srv.set("same", "s")
    fee = harness.watcher.field("fee", str, default="")
    gone = harness.watcher.field("gone", str, default="unset")
    same = harness.watcher.field("same", str, default="")
    seen: list[tuple[str, str]] = []
    fee.on_change(lambda old, new: seen.append((old, new)))

    harness.start()
    _wait_until(lambda: srv.live is not None)
    srv.close_stream()
    srv.set("fee", "2")
    srv.set("gone", None)
    _wait_until(lambda: fee.value == "2" and gone.value == "unset")
    _wait_until(lambda: len(srv.start_versions) == 2)

    assert srv.start_versions == [4, 6]
    assert seen == [("1", "2")]
    assert [(c.old_value, c.new_value) for c in _queued(fee)] == [("1", "2")]
    assert [(c.old_value, c.new_value) for c in _queued(gone)] == [("x", None)]
    assert _queued(same) == []


@pytest.mark.parametrize(
    "code", [grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED], ids=str
)
def test_failed_reload_is_retried(server, harness, code):
    _, srv = server
    srv.set("fee", "1")
    srv.snapshot_errors = {2: code}
    fee = harness.watcher.field("fee", str, default="")

    harness.start()
    _wait_until(lambda: srv.live is not None)
    srv.close_stream()
    srv.set("fee", "2")
    _wait_until(lambda: fee.value == "2")

    assert srv.snapshots == 3


def test_stop_during_reload_does_not_subscribe_again(server):
    addr, srv = server
    srv.set("fee", "1")
    reloading, release = threading.Event(), threading.Event()

    def block_reload(n: int) -> None:
        if n == 2:
            reloading.set()
            release.wait(5)

    srv.after_snapshot = block_reload
    harness = _SyncHarness(addr)
    harness.watcher.field("fee", str, default="")
    harness.start()
    _wait_until(lambda: srv.live is not None)
    srv.close_stream()
    assert reloading.wait(5)

    stopper = threading.Thread(target=harness.close)
    stopper.start()
    _wait_until(harness.watcher._stop_event.is_set)
    release.set()
    stopper.join(5)

    assert not stopper.is_alive()
    assert len(srv.start_versions) == 1
