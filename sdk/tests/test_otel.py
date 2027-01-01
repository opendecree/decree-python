"""Tests for OTel opt-in instrumentation flag.

These use the real opentelemetry-instrumentation-grpc package and a real
in-process gRPC server. Fakes of the package once hid that the SDK imported
names that do not exist in it.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent import futures
from typing import Any
from unittest.mock import patch

import grpc
import grpc.aio
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import opendecree
from opendecree._generated.centralconfig.v1 import (
    config_service_pb2,
    config_service_pb2_grpc,
    types_pb2,
)

_SERVICE = "/centralconfig.v1.ConfigService"


class _ConfigServicer(config_service_pb2_grpc.ConfigServiceServicer):
    """Serves one field and records the metadata of every call."""

    def __init__(self) -> None:
        self.metadata: dict[str, dict[str, str]] = {}
        self.subscribed = threading.Event()
        self.stream_closed = threading.Event()
        self.send_change = threading.Event()

    def _record(self, method: str, context: grpc.ServicerContext) -> None:
        self.metadata[method] = dict(context.invocation_metadata())

    def GetField(self, request: Any, context: grpc.ServicerContext) -> Any:  # noqa: N802
        self._record("GetField", context)
        if request.field_path == "missing":
            context.abort(grpc.StatusCode.NOT_FOUND, "no such field")
        value = types_pb2.ConfigValue(
            field_path=request.field_path, value=types_pb2.TypedValue(string_value="hello")
        )
        return config_service_pb2.GetFieldResponse(value=value)

    def SetField(self, request: Any, context: grpc.ServicerContext) -> Any:  # noqa: N802
        self._record("SetField", context)
        return config_service_pb2.SetFieldResponse()

    def GetConfig(self, request: Any, context: grpc.ServicerContext) -> Any:  # noqa: N802
        self._record("GetConfig", context)
        value = types_pb2.ConfigValue(
            field_path="app.name", value=types_pb2.TypedValue(string_value="before")
        )
        return config_service_pb2.GetConfigResponse(config=types_pb2.Config(values=[value]))

    def Subscribe(self, request: Any, context: grpc.ServicerContext) -> Iterator[Any]:  # noqa: N802
        self._record("Subscribe", context)
        context.add_callback(self.stream_closed.set)
        self.subscribed.set()
        self.send_change.wait(5)
        yield config_service_pb2.SubscribeResponse(
            change=types_pb2.ConfigChange(
                field_path="app.name",
                new_value=types_pb2.TypedValue(string_value="after"),
                version=2,
            )
        )
        self.stream_closed.wait(10)


@pytest.fixture
def server() -> Iterator[tuple[str, _ConfigServicer]]:
    servicer = _ConfigServicer()
    srv = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    config_service_pb2_grpc.add_ConfigServiceServicer_to_server(servicer, srv)
    port = srv.add_insecure_port("127.0.0.1:0")
    srv.start()
    yield f"127.0.0.1:{port}", servicer
    servicer.send_change.set()
    srv.stop(0).wait()


@pytest.fixture(scope="session")
def _exporter() -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)  # can be set only once per process
    return exporter


@pytest.fixture
def spans(_exporter: InMemorySpanExporter) -> Callable[[], list[ReadableSpan]]:
    _exporter.clear()
    return lambda: list(_exporter.get_finished_spans())


def _names(spans: list[ReadableSpan]) -> list[str]:
    return [s.name for s in spans]


def _wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "condition not met within 5 seconds"
        time.sleep(0.01)


class TestSyncClient:
    def test_get_and_set_create_client_spans(self, server, spans):
        addr, _ = server
        with opendecree.ConfigClient(addr, otel=True) as client:
            assert client.get("t1", "app.name") == "hello"
            client.set("t1", "app.name", "world")

        assert _names(spans()) == [f"{_SERVICE}/GetField", f"{_SERVICE}/SetField"]
        assert all(s.kind is trace.SpanKind.CLIENT for s in spans())

    def test_sends_trace_context_and_auth_metadata(self, server, spans):
        addr, servicer = server
        with opendecree.ConfigClient(addr, subject="alice", otel=True) as client:
            client.get("t1", "app.name")

        metadata = servicer.metadata["GetField"]
        trace_id = trace.format_trace_id(spans()[0].context.trace_id)
        assert metadata["traceparent"].split("-")[1] == trace_id
        assert metadata["x-subject"] == "alice"

    def test_failed_rpc_is_recorded_and_still_mapped(self, server, spans):
        addr, _ = server
        with opendecree.ConfigClient(addr, otel=True) as client:
            with pytest.raises(opendecree.NotFoundError):
                client.get("t1", "missing")

        (span,) = spans()
        assert span.status.status_code is trace.StatusCode.ERROR
        assert span.attributes["rpc.grpc.status_code"] == grpc.StatusCode.NOT_FOUND.value[0]

    def test_otel_wraps_user_interceptors(self, server, spans):
        seen: list[bool] = []

        class Recorder(grpc.UnaryUnaryClientInterceptor):
            def intercept_unary_unary(self, continuation, details, request):
                seen.append(trace.get_current_span().is_recording())
                return continuation(details, request)

        addr, _ = server
        with opendecree.ConfigClient(addr, otel=True, interceptors=[Recorder()]) as client:
            client.get("t1", "app.name")
        assert seen == [True]

    def test_watcher_receives_changes_and_stops(self, server, spans):
        addr, servicer = server
        with opendecree.ConfigClient(addr, otel=True) as client:
            watcher = client.watch("t1")
            field = watcher.field("app.name", str, default="")
            watcher.start()
            assert servicer.subscribed.wait(5)
            assert field.value == "before"
            servicer.send_change.set()
            _wait_until(lambda: field.value == "after")
            watcher.stop()
            # The server sees the cancellation before the channel is closed.
            assert servicer.stream_closed.wait(5)

        # The initial load is traced, the long-lived stream is not.
        assert _names(spans()) == [f"{_SERVICE}/GetConfig"]

    def test_otel_false_creates_no_spans(self, server, spans):
        addr, servicer = server
        with opendecree.ConfigClient(addr) as client:
            client.get("t1", "app.name")
        assert spans() == []
        assert "traceparent" not in servicer.metadata["GetField"]


class TestAsyncClient:
    async def test_get_and_set_create_client_spans(self, server, spans):
        addr, _ = server
        async with opendecree.AsyncConfigClient(addr, otel=True) as client:
            assert await client.get("t1", "app.name") == "hello"
            await client.set("t1", "app.name", "world")

        assert _names(spans()) == [f"{_SERVICE}/GetField", f"{_SERVICE}/SetField"]
        assert all(s.kind is trace.SpanKind.CLIENT for s in spans())

    async def test_sends_trace_context_and_auth_metadata(self, server, spans):
        addr, servicer = server
        async with opendecree.AsyncConfigClient(addr, subject="alice", otel=True) as client:
            await client.get("t1", "app.name")

        metadata = servicer.metadata["GetField"]
        trace_id = trace.format_trace_id(spans()[0].context.trace_id)
        assert metadata["traceparent"].split("-")[1] == trace_id
        assert metadata["x-subject"] == "alice"

    async def test_failed_rpc_is_recorded_and_still_mapped(self, server, spans):
        addr, _ = server
        async with opendecree.AsyncConfigClient(addr, otel=True) as client:
            with pytest.raises(opendecree.NotFoundError):
                await client.get("t1", "missing")

        (span,) = spans()
        assert span.status.status_code is trace.StatusCode.ERROR

    async def test_otel_wraps_user_interceptors(self, server, spans):
        seen: list[bool] = []

        class Recorder(grpc.aio.UnaryUnaryClientInterceptor):
            async def intercept_unary_unary(self, continuation, details, request):
                seen.append(trace.get_current_span().is_recording())
                return await continuation(details, request)

        addr, _ = server
        async with opendecree.AsyncConfigClient(
            addr, otel=True, interceptors=[Recorder()]
        ) as client:
            await client.get("t1", "app.name")
        assert seen == [True]

    async def test_watcher_receives_changes_and_stops(self, server, spans):
        addr, servicer = server
        async with opendecree.AsyncConfigClient(addr, otel=True) as client:
            watcher = client.watch("t1")
            field = watcher.field("app.name", str, default="")
            await watcher.start()
            assert await asyncio.to_thread(servicer.subscribed.wait, 5)
            assert field.value == "before"
            servicer.send_change.set()
            for _ in range(500):
                if field.value == "after":
                    break
                await asyncio.sleep(0.01)
            assert field.value == "after"
            await watcher.stop()
            assert await asyncio.to_thread(servicer.stream_closed.wait, 5)

        assert _names(spans()) == [f"{_SERVICE}/GetConfig"]


class TestPackageNotInstalled:
    @pytest.fixture(autouse=True)
    def _blocked(self) -> Iterator[None]:
        with patch.dict(sys.modules, {"opentelemetry.instrumentation.grpc": None}):
            yield

    def test_sync_client_names_the_extra(self):
        with pytest.raises(ImportError, match=r"opendecree\[otel\]"):
            opendecree.ConfigClient("localhost:9090", otel=True)

    async def test_async_client_names_the_extra(self):
        with pytest.raises(ImportError, match=r"opendecree\[otel\]"):
            opendecree.AsyncConfigClient("localhost:9090", otel=True)


def test_import_does_not_load_opentelemetry():
    code = "import sys, opendecree; sys.exit('opentelemetry' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
