from __future__ import annotations

import asyncio
import ssl
from typing import Any, Callable

from cryptography import x509
from cryptography.x509.oid import ExtensionOID
from websockets.exceptions import ConnectionClosed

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
from .handshake import HandshakeStage, ShipHandshakeEngine
from .identity import Identity
from .mdns import ShipPeer
from .spine_app import HeatPumpSpineApplication


class GridBoxPairingNotApproved(RuntimeError):
    """The remote gridBox application has not trusted this bridge SKI yet."""


def client_ssl_context(identity: Identity) -> ssl.SSLContext:
    """TLS context for a self-signed SHIP peer.

    Public-PKI validation does not identify local SHIP peers. The websocket is therefore opened
    with CA validation disabled, then the peer certificate SKI is bound to the independently
    discovered gridBox SKI *before* Connection Mode Init or SPINE is allowed.
    """

    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.load_cert_chain(str(identity.paths.certificate), str(identity.paths.private_key))
    try:
        context.set_ciphers("HIGH:!aNULL:!eNULL:!MD5@SECLEVEL=1")
    except ssl.SSLError:
        pass
    return context


def peer_certificate_ski(websocket: Any) -> str | None:
    transport = getattr(websocket, "transport", None)
    ssl_object = transport.get_extra_info("ssl_object") if transport is not None else None
    if ssl_object is None or not hasattr(ssl_object, "getpeercert"):
        return None
    der = ssl_object.getpeercert(binary_form=True)
    if not der:
        return None
    certificate = x509.load_der_x509_certificate(der)
    try:
        digest = certificate.extensions.get_extension_for_oid(
            ExtensionOID.SUBJECT_KEY_IDENTIFIER
        ).value.digest
    except x509.ExtensionNotFound:
        digest = x509.SubjectKeyIdentifier.from_public_key(certificate.public_key()).digest
    return digest.hex().lower()


class GridBoxShipClient:
    """Active SHIP connection from the compatibility gateway to the discovered gridBox.

    The real field topology shows the gridBox asset scanner can create the VR921 appliance from
    mDNS without initiating an inbound SHIP session. This client therefore follows the normal
    device-side commissioning direction as well: discover the approved gridBox by SKI, connect to
    its current advertised port, bind TLS to the certificate SKI, then expose the same read-only
    SPINE application used by the inbound server.
    """

    def __init__(
        self,
        *,
        identity: Identity,
        application: HeatPumpSpineApplication,
        peer_resolver: Callable[[str], ShipPeer | None],
        allowed_peer_ski: str,
        recorder: EventRecorder,
        retry_s: float = 5.0,
        handshake_timeout_s: float = 15.0,
    ) -> None:
        self.identity = identity
        self.application = application
        self.peer_resolver = peer_resolver
        self.allowed_peer_ski = allowed_peer_ski.lower().replace(":", "")
        self.recorder = recorder
        self.retry_s = max(1.0, float(retry_s))
        self.handshake_timeout_s = max(5.0, float(handshake_timeout_s))
        self.connected_peer: dict[str, Any] | None = None

    @staticmethod
    def _url(peer: ShipPeer) -> str:
        path = peer.path or "/ship/"
        if not path.startswith("/"):
            path = "/" + path
        return f"wss://{peer.host}:{peer.port}{path}"

    async def _recv_binary(self, websocket: Any, timeout: float) -> bytes:
        raw = await asyncio.wait_for(websocket.recv(), timeout=timeout)
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if not isinstance(raw, bytes):
            raise RuntimeError("binary SHIP frame required")
        return raw

    async def _initialize_connection_mode(self, websocket: Any) -> None:
        await websocket.send(encode_connection_mode_init())
        self.recorder.write("gridbox_ship_cmi_tx", {})
        raw = await self._recv_binary(websocket, self.handshake_timeout_s)
        if not is_connection_mode_init(raw):
            raise RuntimeError("gridBox returned invalid SHIP Connection Mode Init")
        self.recorder.write("gridbox_ship_cmi_rx", {})

    async def _handshake(self, websocket: Any) -> str | None:
        engine = ShipHandshakeEngine(self.identity.ship_id)
        for payload in engine.start().outbound:
            await websocket.send(encode_control_frame(payload))
            self.recorder.write("gridbox_ship_control_tx", {"type": next(iter(payload), "unknown")})

        receive_timeout = self.handshake_timeout_s
        while engine.stage is not HandshakeStage.CONNECTED:
            raw = await self._recv_binary(websocket, receive_timeout)
            frame = decode_frame(raw)
            if frame.frame_type is not ShipFrameType.CONTROL:
                continue
            payload = dict(frame.payload)
            message_type = next(iter(payload), "unknown")
            self.recorder.write("gridbox_ship_control_rx", {"type": message_type})

            # The gridBox may keep its half of bilateral trust pending until the normal
            # commissioning UI approves our SKI. Locally the gridBox is already explicitly
            # allow-listed, so remain READY and wait instead of mirroring PENDING back.
            if "connectionHello" in payload and engine.stage is HandshakeStage.HELLO:
                hello = payload.get("connectionHello")
                phase = str(hello.get("phase", "")) if isinstance(hello, dict) else ""
                if phase == "pending":
                    waiting = hello.get("waiting") if isinstance(hello, dict) else None
                    self.recorder.write(
                        "gridbox_ship_pairing_pending",
                        {
                            "waiting": waiting,
                            "bridge_ski": self.identity.ski,
                            "bridge_ship_id": self.identity.ship_id,
                            "local_trust": "ready",
                            "remote_trust": "pending",
                        },
                    )
                    if isinstance(waiting, (int, float)) and waiting > 0:
                        receive_timeout = max(
                            self.handshake_timeout_s, min(float(waiting) / 1000.0 + 5.0, 90.0)
                        )
                    continue

            receive_timeout = self.handshake_timeout_s
            step = engine.observe(payload)
            for outbound in step.outbound:
                await websocket.send(encode_control_frame(outbound))
                self.recorder.write(
                    "gridbox_ship_control_tx", {"type": next(iter(outbound), "unknown")}
                )
            if step.connected:
                break
        return engine.remote_ship_id

    async def _serve_spine(self, websocket: Any) -> None:
        counter = MessageCounter()
        sent_version = -1
        while True:
            if self.application.notification_version != sent_version:
                for datagram in self.application.notifications(counter):
                    await websocket.send(encode_data_frame(datagram))
                    body = datagram.get("datagram", {})
                    header = body.get("header", {}) if isinstance(body, dict) else {}
                    payload = body.get("payload", {}) if isinstance(body, dict) else {}
                    commands = payload.get("cmd", []) if isinstance(payload, dict) else []
                    command_names = [str(key) for item in commands if isinstance(item, dict) for key in item]
                    self.recorder.write(
                        "spine_tx_notify",
                        {
                            "direction": "outbound_gridbox",
                            "commands": command_names,
                            "source": header.get("addressSource"),
                            "destination": header.get("addressDestination"),
                            "power_w": self.application.state.power_w,
                        },
                    )
                sent_version = self.application.notification_version
            try:
                raw = await asyncio.wait_for(websocket.recv(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            except ConnectionClosed:
                return
            if isinstance(raw, str):
                raw = raw.encode("utf-8")
            if not isinstance(raw, bytes):
                return
            frame = decode_frame(raw)
            if frame.frame_type is not ShipFrameType.DATA:
                continue
            datagram = parse_spine_datagram(frame.payload)
            if datagram is None:
                continue
            command = datagram.first_command or {}
            self.recorder.write(
                "gridbox_spine_rx",
                {
                    "classifier": str(datagram.header.classifier),
                    "command": next(iter(command), "unknown"),
                },
            )
            response = self.application.handle(datagram, counter)
            if response is not None:
                await websocket.send(encode_data_frame(response))
                response_cmds = response.get("datagram", {}).get("payload", {}).get("cmd", [])
                response_type = "unknown"
                if response_cmds and isinstance(response_cmds[0], dict):
                    response_type = next(iter(response_cmds[0]), "unknown")
                self.recorder.write("gridbox_spine_tx", {"command": response_type})

    async def run_once(self) -> None:
        try:
            from websockets.asyncio.client import connect
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("websockets package is required") from exc

        peer = self.peer_resolver(self.allowed_peer_ski)
        if peer is None:
            raise RuntimeError("approved gridBox is not currently visible via mDNS")
        peer_ski = (peer.ski or "").lower().replace(":", "")
        if peer_ski != self.allowed_peer_ski:
            raise RuntimeError("resolved gridBox SKI does not match approved SKI")

        url = self._url(peer)
        self.recorder.write(
            "gridbox_connect_attempt",
            {"host": peer.host, "port": peer.port, "path": peer.path, "ship_id": peer.ship_id},
        )
        async with connect(
            url,
            ssl=client_ssl_context(self.identity),
            subprotocols=["ship"],
            open_timeout=self.handshake_timeout_s,
            close_timeout=3,
            ping_interval=None,
            compression=None,
            max_size=256 * 1024,
        ) as websocket:
            actual_ski = peer_certificate_ski(websocket)
            if actual_ski is None:
                raise RuntimeError("gridBox TLS certificate SKI is unavailable")
            if actual_ski != self.allowed_peer_ski:
                raise RuntimeError(
                    f"gridBox TLS certificate SKI mismatch: expected {self.allowed_peer_ski}, got {actual_ski}"
                )
            self.recorder.write("gridbox_tls_verified", {"ski": actual_ski})
            await self._initialize_connection_mode(websocket)
            remote_ship_id = await self._handshake(websocket)
            self.connected_peer = {
                "ski": actual_ski,
                "host": peer.host,
                "port": peer.port,
                "ship_id": remote_ship_id or peer.ship_id,
            }
            self.recorder.write("gridbox_ship_connected", self.connected_peer)
            try:
                await self._serve_spine(websocket)
            finally:
                self.connected_peer = None

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.connected_peer = None
                close_code = getattr(exc, "code", None)
                message = str(exc)[:240]
                if close_code == 4452 or "Node rejected by application" in message:
                    self.recorder.write(
                        "gridbox_pairing_not_approved",
                        {
                            "bridge_ski": self.identity.ski,
                            "bridge_ship_id": self.identity.ship_id,
                            "gridbox_ski": self.allowed_peer_ski,
                            "close_code": close_code or 4452,
                            "action": "approve_bridge_ski_in_gridx_commissioning",
                        },
                    )
                self.recorder.write(
                    "gridbox_ship_error",
                    {"error": type(exc).__name__, "message": message, "close_code": close_code},
                )
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.retry_s)
            except asyncio.TimeoutError:
                pass
