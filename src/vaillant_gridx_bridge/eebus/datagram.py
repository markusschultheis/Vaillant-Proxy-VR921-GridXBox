from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Mapping

from .addressing import SpineAddress


class CmdClassifier(StrEnum):
    READ = "read"
    WRITE = "write"
    REPLY = "reply"
    CALL = "call"
    NOTIFY = "notify"
    RESULT = "result"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class SpineDatagramHeader:
    source: SpineAddress
    destination: SpineAddress
    message_counter: int
    request_counter: int | None = None
    classifier: CmdClassifier = CmdClassifier.UNKNOWN
    ack_request: bool = False
    specification_version: str = "1.3.0"

    def __post_init__(self) -> None:
        if self.message_counter < 0:
            raise ValueError("message_counter must be non-negative")
        if self.request_counter is not None and self.request_counter < 0:
            raise ValueError("request_counter must be non-negative")


@dataclass(frozen=True, slots=True)
class SpineDatagram:
    header: SpineDatagramHeader
    payload: Mapping[str, Any]

    @property
    def first_command(self) -> Mapping[str, Any] | None:
        raw = self.payload.get("cmd")
        if isinstance(raw, Mapping):
            return raw
        if not isinstance(raw, list) or not raw:
            return None
        first: Any = raw[0]
        while isinstance(first, list) and first:
            first = first[0]
        return first if isinstance(first, Mapping) else None


def parse_spine_datagram(ship_payload: Mapping[str, Any]) -> SpineDatagram | None:
    data: Any = ship_payload.get("data")
    if not isinstance(data, Mapping):
        return None
    spine_payload = data.get("payload")
    if not isinstance(spine_payload, Mapping):
        return None
    datagram = spine_payload.get("datagram")
    if not isinstance(datagram, Mapping):
        return None
    header = datagram.get("header")
    payload = datagram.get("payload")
    if not isinstance(header, Mapping) or not isinstance(payload, Mapping):
        return None
    source_raw = header.get("addressSource")
    destination_raw = header.get("addressDestination")
    if not isinstance(source_raw, Mapping) or not isinstance(destination_raw, Mapping):
        return None
    message_counter = header.get("msgCounter")
    if isinstance(message_counter, bool) or not isinstance(message_counter, int):
        return None
    request_counter = header.get("msgCounterReference")
    if isinstance(request_counter, bool) or (request_counter is not None and not isinstance(request_counter, int)):
        return None
    raw_classifier = header.get("cmdClassifier")
    try:
        classifier = CmdClassifier(str(raw_classifier))
    except ValueError:
        classifier = CmdClassifier.UNKNOWN
    try:
        source = SpineAddress.from_mapping(source_raw)
        destination = SpineAddress.from_mapping(destination_raw)
    except ValueError:
        return None
    return SpineDatagram(
        header=SpineDatagramHeader(
            source=source,
            destination=destination,
            message_counter=message_counter,
            request_counter=request_counter,
            classifier=classifier,
            ack_request=bool(header.get("ackRequest", False)),
            specification_version=str(header.get("specificationVersion", "1.3.0")),
        ),
        payload=payload,
    )
