"""Examples are verified, not decorative: run each smoke_test.py.

Each example's ``smoke_test.run_checks()`` drives its app through
TestClient and asserts the headline flows (also runnable standalone:
``python examples/<name>/smoke_test.py``).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def _load_smoke(name: str):
    path = EXAMPLES / name / "smoke_test.py"
    spec = importlib.util.spec_from_file_location(
        f"example_{name}_smoke", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("name", ["chat", "crud_sqlite", "upload_service"])
def test_example_smoke(name: str) -> None:
    _load_smoke(name).run_checks()
