"""Optional OpenTelemetry gRPC instrumentation.

Lazily imports opentelemetry-instrumentation-grpc so the core SDK does not
require OTel as a dependency. Install the optional extra:

    pip install 'opendecree[otel]'

The watchers' Subscribe stream is not traced. It stays open for the life of a
watcher, so its span would end only when the watcher stops. The OTel
interceptor also replaces the stream with a generator that has no ``cancel()``,
which the watcher needs in order to stop.
"""

from __future__ import annotations

from typing import Any

import grpc

_MISSING = (
    "opentelemetry-instrumentation-grpc is required when otel=True. "
    "Install: pip install 'opendecree[otel]'"
)


def instrument_channel(channel: grpc.Channel) -> grpc.Channel:
    """Return *channel* wrapped so that its RPCs create OTel client spans.

    The OTel interceptor implements the interfaces of the package's own
    ``grpcext`` module, so ``grpc.intercept_channel`` rejects it.
    """
    try:
        from opentelemetry.instrumentation.grpc import client_interceptor, filters
        from opentelemetry.instrumentation.grpc.grpcext import intercept_channel
    except ImportError as exc:
        raise ImportError(_MISSING) from exc
    skip_subscribe = filters.negate(filters.method_name("Subscribe"))
    return intercept_channel(channel, client_interceptor(filter_=skip_subscribe))


def make_aio_interceptors() -> list[Any]:
    """Return OTel interceptors for a grpc.aio channel."""
    try:
        from opentelemetry.instrumentation.grpc import aio_client_interceptors, filters
    except ImportError as exc:
        raise ImportError(_MISSING) from exc
    skip_subscribe = filters.negate(filters.method_name("Subscribe"))
    return list(aio_client_interceptors(filter_=skip_subscribe))
