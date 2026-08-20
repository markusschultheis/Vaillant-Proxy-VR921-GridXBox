from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Mapping


class HandshakeStage(StrEnum):
    NEW = "new"
    HELLO = "hello"
    PROTOCOL = "protocol"
    PIN = "pin"
    ACCESS = "access"
    CONNECTED = "connected"
    ABORTED = "aborted"


class ShipRole(StrEnum):
    CLIENT = "client"
    SERVER = "server"


class ShipHandshakeError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class HandshakeStep:
    outbound: tuple[dict[str, Any], ...] = ()
    connected: bool = False
    pairing_pending: bool = False


class ShipHandshakeEngine:
    """Pure, replayable SHIP handshake logic.

    SHIP's protocol-negotiation phase is role dependent: the connection client sends
    ``announceMax`` and the connection server answers with ``select``; the client then confirms
    the same selection. Earlier bridge versions incorrectly used the client sequence for inbound
    server sessions as well. GridX exposes this as either an application rejection (4452) or an
    ``announceMax`` arriving where the bridge expected ``select``.
    """

    def __init__(self, local_ship_id: str, role: ShipRole | str = ShipRole.CLIENT) -> None:
        if not local_ship_id.strip():
            raise ValueError("local_ship_id is required")
        self.local_ship_id = local_ship_id
        self.role = ShipRole(role)
        self.stage = HandshakeStage.NEW
        self.remote_ship_id: str | None = None
        self._server_sent_selection = False

    @staticmethod
    def _protocol_payload(handshake_type: str) -> dict[str, Any]:
        return {
            "messageProtocolHandshake": {
                "handshakeType": handshake_type,
                "version": {"major": 1, "minor": 0},
                "formats": {"format": ["JSON-UTF8"]},
            }
        }

    @staticmethod
    def _validate_protocol(handshake: Mapping[str, Any]) -> None:
        version = handshake.get("version")
        if not isinstance(version, Mapping) or version.get("major") != 1 or version.get("minor", 0) != 0:
            raise ShipHandshakeError("unsupported SHIP protocol version")
        formats = handshake.get("formats")
        if not isinstance(formats, Mapping):
            raise ShipHandshakeError("SHIP protocol format missing")
        offered = formats.get("format")
        if isinstance(offered, str):
            offered = [offered]
        if not isinstance(offered, list) or "JSON-UTF8" not in offered:
            raise ShipHandshakeError("unsupported SHIP protocol format")

    def start(self) -> HandshakeStep:
        if self.stage is not HandshakeStage.NEW:
            raise ShipHandshakeError("handshake already started")
        self.stage = HandshakeStage.HELLO
        return HandshakeStep(outbound=({"connectionHello": {"phase": "ready", "waiting": 60000}},))

    def observe(self, payload: Mapping[str, Any]) -> HandshakeStep:
        if "connectionHello" in payload:
            if self.stage is not HandshakeStage.HELLO:
                raise ShipHandshakeError(f"connectionHello in {self.stage}")
            hello = payload.get("connectionHello")
            hello = hello if isinstance(hello, Mapping) else {}
            phase = str(hello.get("phase", ""))
            if phase == "pending":
                return HandshakeStep(
                    outbound=({"connectionHello": {"phase": "pending", "waiting": 60000}},),
                    pairing_pending=True,
                )
            if phase == "aborted":
                self.stage = HandshakeStage.ABORTED
                raise ShipHandshakeError("peer aborted trust establishment")
            if phase != "ready":
                raise ShipHandshakeError(f"unsupported hello phase {phase!r}")
            self.stage = HandshakeStage.PROTOCOL
            if self.role is ShipRole.CLIENT:
                return HandshakeStep(outbound=(self._protocol_payload("announceMax"),))
            # SHIP server listens for the client's announceMax proposal.
            return HandshakeStep()

        if "messageProtocolHandshakeError" in payload:
            self.stage = HandshakeStage.ABORTED
            raise ShipHandshakeError("peer reported messageProtocolHandshakeError")

        if "messageProtocolHandshake" in payload:
            if self.stage is not HandshakeStage.PROTOCOL:
                raise ShipHandshakeError(f"protocol handshake in {self.stage}")
            handshake = payload.get("messageProtocolHandshake")
            handshake = handshake if isinstance(handshake, Mapping) else {}
            handshake_type = handshake.get("handshakeType")
            self._validate_protocol(handshake)

            if self.role is ShipRole.SERVER:
                if not self._server_sent_selection:
                    if handshake_type != "announceMax":
                        raise ShipHandshakeError("server expected peer protocol announceMax")
                    self._server_sent_selection = True
                    return HandshakeStep(outbound=(self._protocol_payload("select"),))
                if handshake_type != "select":
                    raise ShipHandshakeError("server expected peer protocol select confirmation")
                self.stage = HandshakeStage.PIN
                return HandshakeStep(outbound=({"connectionPinState": {"pinState": "none"}},))

            if handshake_type != "select":
                raise ShipHandshakeError("peer did not select a protocol")
            self.stage = HandshakeStage.PIN
            return HandshakeStep(
                outbound=(
                    self._protocol_payload("select"),
                    {"connectionPinState": {"pinState": "none"}},
                )
            )

        if "connectionPinState" in payload:
            if self.stage is not HandshakeStage.PIN:
                raise ShipHandshakeError(f"PIN state in {self.stage}")
            state = payload.get("connectionPinState")
            state = state if isinstance(state, Mapping) else {}
            if state.get("pinState") != "none":
                raise ShipHandshakeError("PIN authentication is not supported")
            self.stage = HandshakeStage.ACCESS
            return HandshakeStep(outbound=({"accessMethodsRequest": {}},))

        if "accessMethodsRequest" in payload:
            if self.stage is not HandshakeStage.ACCESS:
                raise ShipHandshakeError(f"access methods request in {self.stage}")
            return HandshakeStep(
                outbound=({"accessMethods": {"id": self.local_ship_id, "dnsSd_mDns": {}}},)
            )

        if "accessMethods" in payload:
            if self.stage is not HandshakeStage.ACCESS:
                raise ShipHandshakeError(f"access methods in {self.stage}")
            access = payload.get("accessMethods")
            access = access if isinstance(access, Mapping) else {}
            remote_id = str(access.get("id", "")).strip()
            self.remote_ship_id = remote_id or None
            self.stage = HandshakeStage.CONNECTED
            return HandshakeStep(connected=True)

        return HandshakeStep()
