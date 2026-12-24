"""JSON on the hot path: msgspec when available, stdlib otherwise.

msgspec is a declared dependency, but the fallback matters: a wheel
installed without dependencies (``pip install --no-deps``), an exotic
platform without a msgspec wheel, or ``DARTER_JSON=stdlib`` (the A/B
benchmark switch) must all keep working with identical semantics for
the JSON types handlers actually return.

Parity notes: msgspec encodes ``datetime``/``UUID``/dataclasses that
stdlib rejects; we fall back to stdlib on encode errors so error
behaviour for unserializable values stays the stdlib ``TypeError``.
Decode errors from both are ``ValueError`` subclasses.
"""

from __future__ import annotations

import json as _stdlib
import os
from typing import Any

__all__ = ["BACKEND", "dumps", "loads"]

_encoder: Any = None
_decoder: Any = None
BACKEND = "stdlib"

if os.environ.get("DARTER_JSON", "").lower() != "stdlib":
    try:
        import msgspec

        _encoder = msgspec.json.Encoder()
        _decoder = msgspec.json.Decoder()
        BACKEND = "msgspec"
    except ImportError:  # pragma: no cover - exercised via env switch
        _encoder = None
        _decoder = None


def dumps(value: Any) -> bytes:
    """Encode to JSON bytes (compact, UTF-8)."""
    if _encoder is not None:
        try:
            result: bytes = _encoder.encode(value)
            return result
        except (TypeError, ValueError):
            pass  # stdlib below raises the familiar error / handles it
    return _stdlib.dumps(value, separators=(",", ":")).encode("utf-8")


def loads(data: bytes | str) -> Any:
    """Decode JSON bytes/str to Python values."""
    if _decoder is not None:
        return _decoder.decode(data)
    return _stdlib.loads(data)
