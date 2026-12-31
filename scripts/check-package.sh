#!/usr/bin/env bash
# Installs a built wheel into an empty virtual environment and imports every
# module of the SDK.
#
# The dev tools (pytest, mypy and others) hide a missing runtime dependency. An
# empty environment only gets what "dependencies" in pyproject.toml lists, as a
# user's environment does.
#
# Usage: scripts/check-package.sh path/to/opendecree-*.whl
set -euo pipefail

wheel="$(realpath "${1:?usage: $0 path/to/wheel}")"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

python3 -m venv "$tmp/venv"
"$tmp/venv/bin/pip" install --quiet --disable-pip-version-check "$wheel"

cd "$tmp"
"$tmp/venv/bin/python" - <<'PY'
import importlib
import pkgutil

import opendecree

names = [m.name for m in pkgutil.walk_packages(opendecree.__path__, "opendecree.")]
for name in names:
    importlib.import_module(name)
print(f"OK: opendecree and {len(names)} modules import after a clean install")
PY
