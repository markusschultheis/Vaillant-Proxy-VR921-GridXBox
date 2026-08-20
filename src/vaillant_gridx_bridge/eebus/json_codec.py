from __future__ import annotations

import json
from collections import OrderedDict
from typing import Any


def _wrap(value: Any) -> Any:
    if isinstance(value, dict):
        return [{key: _wrap(item)} for key, item in value.items()]
    if isinstance(value, list):
        return [_wrap(item) for item in value]
    return value


def encode_eebus_json(payload: dict[str, Any]) -> str:
    """Encode standard JSON object to the array-wrapped EEBUS JSON representation."""
    converted = _wrap(payload)
    text = json.dumps(converted, separators=(",", ":"), ensure_ascii=False)
    if text.startswith("[") and text.endswith("]"):
        return text[1:-1]
    return text


def decode_eebus_json(payload_text: str) -> dict[str, Any]:
    """Decode the array-wrapped representation used by observed SHIP/SPINE peers.

    This parser is structural rather than a byte-replacement shortcut. It accepts one or more
    top-level single-key objects and recursively merges wrapped objects.
    """
    cleaned = payload_text.strip("\x00 \r\n\t")
    parsed = json.loads(f"[{cleaned}]", object_pairs_hook=OrderedDict)

    def unwrap(value: Any) -> Any:
        if isinstance(value, list):
            if value and all(isinstance(item, dict) and len(item) == 1 for item in value):
                merged: dict[str, Any] = {}
                for item in value:
                    for key, child in item.items():
                        merged[key] = unwrap(child)
                return merged
            return [unwrap(item) for item in value]
        if isinstance(value, dict):
            return {key: unwrap(child) for key, child in value.items()}
        return value

    result = unwrap(parsed)
    if not isinstance(result, dict):
        raise ValueError("EEBUS payload did not decode to an object")
    return result
