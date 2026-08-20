from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Mapping

from .json_codec import decode_eebus_json, encode_eebus_json


SHIP_CONNECTION_MODE_INIT = b"\x00\x00"


def encode_connection_mode_init() -> bytes:
    """Return the SHIP Connection Mode Init (CMI) frame used before control messages."""
    return SHIP_CONNECTION_MODE_INIT


def is_connection_mode_init(raw: bytes) -> bool:
    return raw == SHIP_CONNECTION_MODE_INIT


class ShipFrameType(IntEnum):
    CONTROL = 0x01
    DATA = 0x02


@dataclass(frozen=True, slots=True)
class ShipFrame:
    frame_type: ShipFrameType
    payload: Mapping[str, Any]


def encode_control_frame(payload: Mapping[str, Any]) -> bytes:
    return bytes([ShipFrameType.CONTROL]) + encode_eebus_json(dict(payload)).encode("utf-8")


def encode_data_frame(spine_payload: Mapping[str, Any]) -> bytes:
    """Encode SHIP DATA while preserving the already EEBUS-encoded SPINE payload.

    Field-proven SHIP stacks treat the nested SPINE payload as a raw message instead of applying
    a second recursive array wrapping pass. A placeholder is used to model that behavior.
    """

    spine_encoded = encode_eebus_json(dict(spine_payload))
    placeholder = {"__hems_spine_placeholder__": True}
    envelope = {
        "data": {
            "header": {"protocolId": "ee1.0"},
            "payload": placeholder,
        }
    }
    encoded = encode_eebus_json(envelope)
    placeholder_encoded = "[{\"__hems_spine_placeholder__\":true}]"
    if placeholder_encoded not in encoded:
        raise RuntimeError("SHIP data placeholder encoding changed unexpectedly")
    encoded = encoded.replace(placeholder_encoded, spine_encoded, 1)
    return bytes([ShipFrameType.DATA]) + encoded.encode("utf-8")


def decode_frame(raw: bytes) -> ShipFrame:
    if not isinstance(raw, bytes) or len(raw) < 2:
        raise ValueError("SHIP frame must contain type byte and payload")
    try:
        frame_type = ShipFrameType(raw[0])
    except ValueError as exc:
        raise ValueError(f"unsupported SHIP frame type 0x{raw[0]:02x}") from exc
    payload = decode_eebus_json(raw[1:].decode("utf-8", errors="strict"))
    return ShipFrame(frame_type=frame_type, payload=payload)
