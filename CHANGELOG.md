# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Fixed

- The watchers no longer miss a change that is made while they start, between loading the current
  values and opening the stream.
- The watchers now load the current values again when they reconnect, and report fields that
  changed in the meantime. Before, such a change was missed until the field changed again.

## [0.4.0a2] - 2027-01-01

### Changed

- Minimum dependency versions raised: `grpcio` 1.86.0 and `googleapis-common-protos` 1.75.3
- Proto stubs regenerated for decree v0.12.0-alpha.6

### Fixed

- Importing the SDK after a clean install no longer fails with `No module named 'packaging'`.
  The server version check needs this package, and it is now declared as a dependency.
- `otel=True` no longer fails with an `ImportError` when `opendecree[otel]` is installed. Get
  and set RPCs now create spans. The long-lived stream of a watcher is not traced.

## [0.4.0a1] - 2026-06-19

This version fails on import unless the `packaging` package is installed. Use 0.4.0a2 instead.

### Added

- `TimeoutError` (DEADLINE\_EXCEEDED), `ResourceExhaustedError`, `CancelledError`, and
  `UnimplementedError` exception types extending the existing error hierarchy
- `DecreeError` captures `trailing_metadata` from gRPC errors, preserving `google.rpc.RetryInfo`
  and `ErrorInfo` trailers
- `description`, `value_description`, and `expected_checksum` keyword arguments on `set()` and
  `set_many()` for all sync and async client types
- `datetime`, `dict`, `list`, and URL type coercion when reading values
- `otel=True` client option for OpenTelemetry tracing, with the `opendecree[otel]` extra (works
  from 0.4.0a2)
- `interceptors` client option for custom gRPC interceptors
- `check_version` client option to check server compatibility on the first call
- `on_callback_error` hook on watched fields
- `RetryConfig.total_timeout` limits the total time spent across all attempts

### Changed

- **Breaking:** `set_many()` takes a list of `FieldUpdate` objects instead of a dict
- **Breaking:** the `ConfigValue` class is no longer exported; no method used it
- **Breaking:** the type parameter of `get()` is now called `value_type`
- `server_version` property replaced by `get_server_version()` method on all client classes
  (property was not async-safe)
- `RESOURCE_EXHAUSTED` errors are now retried by default
- Change queues of watched fields are limited to 1024 entries by default. When a queue is full,
  the oldest entry is dropped.
- Proto stubs regenerated for decree v0.12.0-alpha.3

### Fixed

- `set()` and `set_many()` now work for fields that are not strings. The value is sent with the
  type that matches its Python type.
- `SUPPORTED_SERVER_VERSION` corrected to `>=0.8.0,<1.0.0` (was `>=0.3.0,<1.0.0`)
- `__version__` now matches the installed package version
- A field whose type changes on the server falls back to its default value instead of stopping
  the watcher
- Auth metadata now forwarded to `GetConfig` and `Subscribe` in `AsyncConfigWatcher`
- Insecure Bearer tokens now log a warning; composite channel credentials used on TLS channels
- Sync stream closing without an error now triggers exponential backoff before reconnect
- `ConfigWatcher.stop()` cancels the gRPC stream to prevent thread leaks on shutdown
- `py.typed` marker and `.pyi` stubs now included in the published wheel
- Writes are no longer retried on `DEADLINE_EXCEEDED`
- Generated proto imports use absolute package paths instead of `sys.path` injection

## [0.3.0a1] - 2026-04-27

### Changed

- Proto stubs regenerated for decree v0.10.0-alpha.1

### Fixed

- `spec_version` field name corrected in example seed (was `syntax`)

## [0.2.0a1] - 2026-04-16

### Changed

- Proto stubs regenerated for decree v0.8.0-alpha.1

## [0.2.0] - 2026-04-14

### Added

- End-to-end examples with seed data, proto generation, and multi-tenant usage
- Multi-tenant usage documentation
- Alpha status disclaimer in README and package classifiers

## [0.1.0] - 2026-04-12

### Added

- ConfigClient (sync) with `@overload` typed `get()` returning str/int/float/bool/timedelta
- AsyncConfigClient mirroring the sync API with async/await
- ConfigWatcher with `WatchedField[T]` for live config subscriptions (background thread)
- AsyncConfigWatcher for asyncio-native subscriptions (background task)
- Error hierarchy mapping gRPC status codes to typed Python exceptions
- Exponential backoff retry with jitter for transient gRPC errors
- Auth metadata interceptors (x-subject, x-role, x-tenant-id, Bearer token)
- Context managers for all client and watcher lifecycles
- `on_change` callbacks and `changes()` iterators on watched fields
- Auto-reconnect with backoff on subscription stream failures

[0.4.0a2]: https://github.com/opendecree/decree-python/releases/tag/v0.4.0a2
[0.4.0a1]: https://github.com/opendecree/decree-python/releases/tag/v0.4.0a1
[0.3.0a1]: https://github.com/opendecree/decree-python/releases/tag/v0.3.0a1
[0.2.0]: https://github.com/opendecree/decree-python/releases/tag/v0.2.0
[0.1.0]: https://github.com/opendecree/decree-python/releases/tag/v0.1.0
[0.2.0a1]: https://github.com/opendecree/decree-python/releases/tag/v0.2.0a1
