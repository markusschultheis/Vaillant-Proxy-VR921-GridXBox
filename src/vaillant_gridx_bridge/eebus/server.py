from __future__ import annotations

import asyncio
import ssl
from typing import Any, Callable

from ..recorder import EventRecorder
from .builders import MessageCounter
from .datagram import parse_spine_datagram
from .frame import (
    ShipFrameType,
    decode_frame,
    encode_connection_mode_init,
    encode_control_frame,
    encode_data_frame,
    is_connection_mode_init,
)
from .handshake import HandshakeStage, ShipHandshakeEngine, ShipRole
from .identity import Identity
from .mdns import ShipPeer
from .spine_app import HeatPumpSpineApplication


def server_ssl_context(identity: Identity) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(identity.paths.certificate), str(identity.paths.private_key))
    context.verify_mode = ssl.CERT_NONE
    try:
        context.set_ciphers("HIGH:!aNULL:!eNULL:!MD5@SECLEVEL=1")
    except ssl.SSLError:
        pass
    return context


class ShipHeatPumpServer:
    """Inbound SHIP server for a gridBox commissioning scan.

    The configured peer SKI is checked against separately observed mDNS metadata before SHIP is
    accepted. 0.1 does not claim certificate-bound peer authentication; this is an explicit lab
    commissioning boundary and is recorded in status/README.
    """

    def __init__(
        self,
        *,
        identity: Identity,
        application: HeatPumpSpineApplication,
        peer_resolver: Callable[[str], ShipPeer | None],
        allowed_peer_ski: str,
        recorder: EventRecorder,
        host: str = "0.0.0.0",
        port: int = 12480,
        path: str = "/ship/",
    ) -> None:
        self.identity = identity
        self.application = application
        self.peer_resolver = peer_resolver
        self.allowed_peer_ski = allowed_peer_ski.lower().replace(":", "")
        self.recorder = recorder
        self.host, self.port, self.path = host, int(port), path
        self._server: Any | None = None
        self.connections_total = 0
        self.connected_peer: dict[str, Any] | None = None

    async def start(self) -> None:
        from websockets.asyncio.server import serve
        if self._server is not None:
            return
        self._server = await serve(
            self._handle, self.host, self.port,
            ssl=server_ssl_context(self.identity), subprotocols=["ship"],
            compression=None, ping_interval=None, close_timeout=3,
            max_size=256 * 1024, server_header=None,
        )

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
            await server.wait_closed()

    @staticmethod
    def _remote_host(ws: Any) -> str | None:
        remote = getattr(ws, "remote_address", None)
        return str(remote[0]) if isinstance(remote, tuple) and remote else None

    @staticmethod
    def _request_path(ws: Any) -> str | None:
        request = getattr(ws, "request", None)
        value = getattr(request, "path", None)
        if isinstance(value, str):
            return value.split("?", 1)[0]
        return None

    async def _resolve_allowed_peer(self, host: str | None) -> ShipPeer | None:
        if not host:
            return None
        for _ in range(10):
            peer = self.peer_resolver(host)
            if peer is not None:
                ski = (peer.ski or "").lower().replace(":", "")
                return peer if ski == self.allowed_peer_ski else None
            await asyncio.sleep(0.2)
        return None

    async def _handshake(self, ws: Any, first_payload: dict[str, Any]) -> str | None:
        engine = ShipHandshakeEngine(self.identity.ship_id, role=ShipRole.SERVER)
        for payload in engine.start().outbound:
            await ws.send(encode_control_frame(payload))
            self.recorder.write(
                "ship_control_tx",
                {"type": next(iter(payload), "unknown"), "stage": engine.stage.value},
            )

        payload = first_payload
        while engine.stage is not HandshakeStage.CONNECTED:
            message_type = next(iter(payload), "unknown")
            detail: dict[str, Any] = {"type": message_type, "stage": engine.stage.value}
            message = payload.get(message_type)
            if message_type == "connectionHello" and isinstance(message, dict):
                detail["phase"] = message.get("phase")
                detail["waiting"] = message.get("waiting")
            elif message_type == "messageProtocolHandshake" and isinstance(message, dict):
                detail["handshake_type"] = message.get("handshakeType")
                version = message.get("version")
                if isinstance(version, dict):
                    detail["version"] = {
                        "major": version.get("major"),
                        "minor": version.get("minor"),
                    }
                formats = message.get("formats")
                if isinstance(formats, dict):
                    detail["formats"] = formats.get("format")
            elif message_type == "connectionPinState" and isinstance(message, dict):
                detail["pin_state"] = message.get("pinState")
            elif message_type == "accessMethods" and isinstance(message, dict):
                # Only protocol metadata is recorded. Never persist credentials or raw frames.
                detail["peer_id"] = message.get("id")
                detail["mdns"] = "dnsSd_mDns" in message
            self.recorder.write("ship_control_rx", detail)

            # The gridBox may keep its side pending until the user approves this bridge SKI in
            # commissioning. The bridge already trusts only the configured gridBox SKI, so its
            # own side remains READY. Do not downgrade to PENDING and do not tear the session down.
            if "connectionHello" in payload and engine.stage is HandshakeStage.HELLO:
                hello = payload.get("connectionHello")
                phase = str(hello.get("phase", "")) if isinstance(hello, dict) else ""
                if phase == "pending":
                    waiting = hello.get("waiting") if isinstance(hello, dict) else None
                    self.recorder.write(
                        "ship_pairing_pending",
                        {
                            "waiting": waiting,
                            "bridge_ski": self.identity.ski,
                            "bridge_ship_id": self.identity.ship_id,
                            "local_trust": "ready",
                            "remote_trust": "pending",
                        },
                    )
                    timeout = 75.0
                    if isinstance(waiting, (int, float)) and waiting > 0:
                        timeout = max(10.0, min(float(waiting) / 1000.0 + 5.0, 90.0))
                    raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                    if isinstance(raw, str):
                        raw = raw.encode()
                    if not isinstance(raw, bytes):
                        raise RuntimeError("binary SHIP frame required")
                    frame = decode_frame(raw)
                    if frame.frame_type is not ShipFrameType.CONTROL:
                        continue
                    payload = dict(frame.payload)
                    continue

            stage_before = engine.stage.value
            step = engine.observe(payload)
            for outbound in step.outbound:
                await ws.send(encode_control_frame(outbound))
                out_type = next(iter(outbound), "unknown")
                out_detail: dict[str, Any] = {
                    "type": out_type,
                    "stage_before": stage_before,
                    "stage_after": engine.stage.value,
                }
                out_message = outbound.get(out_type)
                if out_type == "messageProtocolHandshake" and isinstance(out_message, dict):
                    out_detail["handshake_type"] = out_message.get("handshakeType")
                elif out_type == "connectionHello" and isinstance(out_message, dict):
                    out_detail["phase"] = out_message.get("phase")
                elif out_type == "connectionPinState" and isinstance(out_message, dict):
                    out_detail["pin_state"] = out_message.get("pinState")
                elif out_type == "accessMethods" and isinstance(out_message, dict):
                    out_detail["local_id"] = out_message.get("id")
                    out_detail["mdns"] = "dnsSd_mDns" in out_message
                self.recorder.write("ship_control_tx", out_detail)
            if step.connected:
                break

            raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
            if isinstance(raw, str):
                raw = raw.encode()
            if not isinstance(raw, bytes):
                raise RuntimeError("binary SHIP frame required")
            frame = decode_frame(raw)
            if frame.frame_type is not ShipFrameType.CONTROL:
                continue
            payload = dict(frame.payload)
        return engine.remote_ship_id

    async def _serve_spine(self, ws: Any) -> None:
        counter = MessageCounter()
        sent_version = -1
        while True:
            # Push subscription notifications whenever the upstream live state changes.
            if self.application.notification_version != sent_version:
                for datagram in self.application.notifications(counter):
                    await ws.send(encode_data_frame(datagram))
                    body = datagram.get("datagram", {})
                    header = body.get("header", {}) if isinstance(body, dict) else {}
                    payload = body.get("payload", {}) if isinstance(body, dict) else {}
                    commands = payload.get("cmd", []) if isinstance(payload, dict) else []
                    command_names = [str(key) for item in commands if isinstance(item, dict) for key in item]
                    event_data = {
                        "commands": command_names,
                        "source": header.get("addressSource"),
                        "destination": header.get("addressDestination"),
                    }
                    # Only Measurement notifications carry electrical power semantics. 0.1.19
                    # attached the global source power to every diagnostic notify event, including
                    # HVAC state notifications, which was misleading even though the SPINE payload
                    # itself was correct.
                    if "measurementListData" in command_names:
                        event_data["power_w"] = self.application.state.power_w
                    self.recorder.write("spine_tx_notify", event_data)
                sent_version = self.application.notification_version
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            except Exception as exc:
                self.recorder.write(
                    "spine_session_closed",
                    {
                        "error": type(exc).__name__,
                        "message": str(exc)[:240],
                        "close_code": getattr(ws, "close_code", None),
                        "close_reason": getattr(ws, "close_reason", None),
                    },
                )
                return
            if isinstance(raw, str):
                raw = raw.encode()
            if not isinstance(raw, bytes):
                return
            frame = decode_frame(raw)
            if frame.frame_type is not ShipFrameType.DATA:
                continue
            datagram = parse_spine_datagram(frame.payload)
            if datagram is None:
                continue
            response = self.application.handle(datagram, counter)
            if response is not None:
                response_datagram = response.get("datagram", {})
                response_header = response_datagram.get("header", {}) if isinstance(response_datagram, dict) else {}
                response_payload = response_datagram.get("payload", {}) if isinstance(response_datagram, dict) else {}
                response_cmds = response_payload.get("cmd", []) if isinstance(response_payload, dict) else []
                command_names: list[str] = []
                if isinstance(response_cmds, list):
                    for item in response_cmds:
                        if isinstance(item, dict):
                            command_names.extend(str(key) for key in item)
                await ws.send(encode_data_frame(response))
                self.recorder.write(
                    "spine_tx_reply",
                    {
                        "classifier": response_header.get("cmdClassifier"),
                        "commands": command_names,
                        "msg_counter": response_header.get("msgCounter"),
                        "msg_counter_reference": response_header.get("msgCounterReference"),
                        "source": response_header.get("addressSource"),
                        "destination": response_header.get("addressDestination"),
                    },
                )

    async def _handle(self, ws: Any) -> None:
        self.connections_total += 1
        remote_host = self._remote_host(ws)
        self.recorder.write("ship_connect", {"remote_host": remote_host, "direction": "inbound"})
        try:
            if self._request_path(ws) != self.path or getattr(ws, "subprotocol", None) != "ship":
                await ws.close(code=1008, reason="SHIP endpoint required")
                return
            peer = await self._resolve_allowed_peer(remote_host)
            if peer is None:
                self.recorder.write("ship_rejected", {"remote_host": remote_host, "reason": "peer_ski_not_allowed_or_not_discovered"})
                await ws.close(code=1008, reason="peer not approved by discovered SKI")
                return
            self.recorder.write(
                "gridbox_inbound_accepted",
                {"remote_host": remote_host, "ski": peer.ski, "ship_id": peer.ship_id},
            )
            raw = await asyncio.wait_for(ws.recv(), timeout=8.0)
            if isinstance(raw, str):
                raw = raw.encode()
            if not isinstance(raw, bytes) or not is_connection_mode_init(raw):
                self.recorder.write(
                    "ship_cmi_error",
                    {"remote_host": remote_host, "reason": "invalid_or_missing_cmi"},
                )
                await ws.close(code=1002, reason="SHIP Connection Mode Init required")
                return
            self.recorder.write("ship_cmi_rx", {"remote_host": remote_host})
            await ws.send(encode_connection_mode_init())
            self.recorder.write("ship_cmi_tx", {"remote_host": remote_host})
            raw = await asyncio.wait_for(ws.recv(), timeout=8.0)
            if isinstance(raw, str): raw = raw.encode()
            frame = decode_frame(raw) if isinstance(raw, bytes) else None
            if frame is None or frame.frame_type is not ShipFrameType.CONTROL or "connectionHello" not in frame.payload:
                await ws.close(code=1002, reason="SHIP connectionHello required")
                return
            remote_ship_id = await self._handshake(ws, dict(frame.payload))
            self.connected_peer = {"ski": peer.ski, "name": peer.name, "ship_id": remote_ship_id, "host": peer.host}
            self.recorder.write("ship_connected", self.connected_peer)
            await self._serve_spine(ws)
        except asyncio.TimeoutError:
            self.recorder.write("ship_error", {"remote_host": remote_host, "error": "timeout"})
            try: await ws.close(code=1000, reason="SHIP timeout")
            except Exception: pass
        except Exception as exc:
            self.recorder.write("ship_error", {"remote_host": remote_host, "error": type(exc).__name__, "message": str(exc)[:200]})
            try: await ws.close(code=1011, reason="SHIP bridge error")
            except Exception: pass
        finally:
            self.connected_peer = None
