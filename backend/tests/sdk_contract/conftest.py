"""Loads the SDK from sdk/src at test time, so neither package depends on the other."""

import importlib
import sys
from pathlib import Path
from types import ModuleType

from tests.executions.conftest import _wipe_identity_rows, ingest_key  # noqa: F401
from tests.tenants.conftest import owner  # noqa: F401

SDK_SRC = Path(__file__).resolve().parents[3] / "sdk" / "src"


def load_sdk(module: str) -> ModuleType:
    if str(SDK_SRC) not in sys.path:
        sys.path.insert(0, str(SDK_SRC))
    return importlib.import_module(module)
