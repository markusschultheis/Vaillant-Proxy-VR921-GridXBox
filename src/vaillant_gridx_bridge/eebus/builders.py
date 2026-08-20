from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .addressing import SpineAddress
from .datagram import SpineDatagram


@dataclass(slots=True)
class MessageCounter:
    """Monotonic SPINE msgCounter generator for one session."""

    value: int = 1

    def next(self) -> int:
        if self.value < 0:
            raise ValueError("message counter must be non-negative")
        current = self.value
        self.value += 1
        return current


def build_read_datagram(
    *,
    source: SpineAddress,
    destination: SpineAddress,
    command: Mapping[str, Any],
    message_counter: int,
    specification_version: str = "1.3.0",
    ack_request: bool = True,
) -> dict[str, Any]:
    if message_counter < 0:
        raise ValueError("message_counter must be non-negative")
    return {
        "datagram": {
            "header": {
                "specificationVersion": specification_version,
                "addressSource": source.to_mapping(),
                "addressDestination": destination.to_mapping(),
                "msgCounter": message_counter,
                "cmdClassifier": "read",
                "ackRequest": ack_request,
            },
            "payload": {"cmd": [dict(command)]},
        }
    }


def build_write_datagram(
    *,
    source: SpineAddress,
    destination: SpineAddress,
    command: Mapping[str, Any],
    message_counter: int,
    specification_version: str = "1.3.0",
    ack_request: bool = True,
) -> dict[str, Any]:
    """Build one application-level SPINE WRITE datagram.

    The caller is responsible for validating the concrete device/function payload before invoking
    this builder.  The builder only encodes the protocol classifier and addresses; it does not
    grant control authority by itself.
    """
    if message_counter < 0:
        raise ValueError("message_counter must be non-negative")
    return {
        "datagram": {
            "header": {
                "specificationVersion": specification_version,
                "addressSource": source.to_mapping(),
                "addressDestination": destination.to_mapping(),
                "msgCounter": message_counter,
                "cmdClassifier": "write",
                "ackRequest": ack_request,
            },
            "payload": {"cmd": [dict(command)]},
        }
    }


def build_call_datagram(
    *,
    source: SpineAddress,
    destination: SpineAddress,
    command: Mapping[str, Any],
    message_counter: int,
    specification_version: str = "1.3.0",
    ack_request: bool = True,
) -> dict[str, Any]:
    """Build a SPINE CALL datagram.

    CALL is used here for protocol/session setup such as NodeManagement subscriptions.
    It must not be confused with an application-level device control write.
    """
    if message_counter < 0:
        raise ValueError("message_counter must be non-negative")
    return {
        "datagram": {
            "header": {
                "specificationVersion": specification_version,
                "addressSource": source.to_mapping(),
                "addressDestination": destination.to_mapping(),
                "msgCounter": message_counter,
                "cmdClassifier": "call",
                "ackRequest": ack_request,
            },
            "payload": {"cmd": [dict(command)]},
        }
    }


def reply_addresses(request: SpineDatagram, *, local_device_address: str) -> tuple[SpineAddress, SpineAddress]:
    """Build reply addresses while preserving the peer's omitted-device convention.

    Field-proven VR921 traffic may omit ``device`` from the destination used to address the local
    peer. Injecting it unconditionally into the reply source can break interoperability, so we only
    replace it when the request actually carried a device field there.
    """

    destination = request.header.source
    request_destination = request.header.destination
    source = SpineAddress(
        device=local_device_address if request_destination.device else None,
        entity=request_destination.entity,
        feature=request_destination.feature,
    )
    return source, destination


def build_reply_datagram(
    *,
    request: SpineDatagram,
    local_device_address: str,
    command: Mapping[str, Any],
    message_counter: int,
) -> dict[str, Any]:
    source, destination = reply_addresses(request, local_device_address=local_device_address)
    return {
        "datagram": {
            "header": {
                "specificationVersion": request.header.specification_version,
                "addressSource": source.to_mapping(),
                "addressDestination": destination.to_mapping(),
                "msgCounter": message_counter,
                "msgCounterReference": request.header.message_counter,
                "cmdClassifier": "reply",
            },
            "payload": {"cmd": [dict(command)]},
        }
    }


def build_result_ok(
    *,
    request: SpineDatagram,
    local_device_address: str,
    message_counter: int,
) -> dict[str, Any]:
    source, destination = reply_addresses(request, local_device_address=local_device_address)
    return {
        "datagram": {
            "header": {
                "specificationVersion": request.header.specification_version,
                "addressSource": source.to_mapping(),
                "addressDestination": destination.to_mapping(),
                "msgCounter": message_counter,
                "msgCounterReference": request.header.message_counter,
                "cmdClassifier": "result",
            },
            "payload": {"cmd": [{"resultData": {"errorNumber": 0}}]},
        }
    }
