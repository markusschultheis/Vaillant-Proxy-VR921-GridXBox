from __future__ import annotations

import asyncio
import socket
import threading
from dataclasses import dataclass
from typing import Any

from .identity import Identity


def _decode(v: Any) -> str:
    return v.decode("utf-8", errors="replace") if isinstance(v, bytes) else str(v)


@dataclass(frozen=True, slots=True)
class ShipPeer:
    name: str
    host: str
    port: int
    ski: str | None
    ship_id: str | None
    brand: str | None
    model: str | None
    device_type: str | None
    path: str = "/ship/"
    register: bool | None = None
    txtvers: str | None = None


def _peer(info: Any) -> ShipPeer:
    props = {_decode(k).lower(): _decode(v) for k, v in (getattr(info, "properties", {}) or {}).items()}
    addresses = list(info.parsed_addresses()) if hasattr(info, "parsed_addresses") else []
    host = addresses[0] if addresses else str(getattr(info, "server", "")).rstrip(".")
    path = props.get("path", "/ship/")
    if not path.startswith("/"):
        path = "/" + path
    if not path.endswith("/"):
        path += "/"
    return ShipPeer(
        name=str(getattr(info, "name", "unknown")), host=host, port=int(info.port),
        ski=(props.get("ski") or props.get("s") or "").lower() or None,
        ship_id=props.get("id"), brand=props.get("brand"), model=props.get("model"),
        device_type=props.get("type"), path=path,
        register=(props.get("register", "").lower() == "true") if "register" in props else None,
        txtvers=props.get("txtvers"),
    )


class PeerDirectory:
    """Thread-backed passive SHIP peer directory.

    Discovery is intentionally kept on the synchronous zeroconf API, but all lifecycle calls from
    the bridge's asyncio runtime are executed in a worker thread. This prevents the sync zeroconf
    facade from blocking/waiting on the very asyncio loop that owns the bridge.
    """

    def __init__(self, *, exclude_ski: str | None = None) -> None:
        self.exclude_ski = exclude_ski.lower() if exclude_ski else None
        self._peers: dict[str, ShipPeer] = {}
        self._lock = threading.Lock()
        self._zc = None
        self._browser = None

    def start(self) -> None:
        from zeroconf import ServiceBrowser, ServiceListener, Zeroconf
        if self._zc is not None:
            return
        outer = self

        class Listener(ServiceListener):
            def add_service(self, zc, service_type, name):
                info = zc.get_service_info(service_type, name, timeout=1500)
                if info is None:
                    return
                try:
                    item = _peer(info)
                except Exception:
                    return
                if outer.exclude_ski and item.ski == outer.exclude_ski:
                    return
                outer._remember(item)

            update_service = add_service

            def remove_service(self, zc, service_type, name):
                outer._forget(name)

        self._zc = Zeroconf()
        self._browser = ServiceBrowser(self._zc, "_ship._tcp.local.", Listener())

    async def async_start(self) -> None:
        await asyncio.to_thread(self.start)

    def stop(self) -> None:
        if self._browser is not None:
            self._browser.cancel()
        if self._zc is not None:
            self._zc.close()
        self._browser = self._zc = None

    async def async_stop(self) -> None:
        await asyncio.to_thread(self.stop)

    def _remember(self, item: ShipPeer) -> None:
        # A single Linux host can advertise several independent SHIP services.
        # This is exactly our field setup: HEMS Core and the Vaillant/GridX bridge
        # share one host IPv4 but use different service names, ports and SKIs.
        # Keying by host would silently collapse one peer into the other.
        with self._lock:
            self._peers[item.name] = item

    def _forget(self, name: str) -> None:
        with self._lock:
            self._peers.pop(name, None)

    def by_host(self, host: str) -> ShipPeer | None:
        with self._lock:
            matches = [peer for peer in self._peers.values() if peer.host == host]
        if not matches:
            return None
        # Stable ordering. The current server only uses this resolver for the
        # separately allow-listed gridBox, which has a dedicated LAN address.
        return sorted(matches, key=lambda p: (p.port, p.name))[0]

    def by_ski(self, ski: str) -> ShipPeer | None:
        normalized = str(ski).lower().replace(":", "")
        with self._lock:
            matches = [
                peer for peer in self._peers.values()
                if (peer.ski or "").lower().replace(":", "") == normalized
            ]
        if not matches:
            return None
        return sorted(matches, key=lambda p: (p.host, p.port, p.name))[0]

    def list(self) -> tuple[ShipPeer, ...]:
        with self._lock:
            return tuple(sorted(self._peers.values(), key=lambda p: (p.host, p.port, p.name)))


class Advertiser:
    SERVICE_TYPE = "_ship._tcp.local."

    def __init__(
        self,
        identity: Identity,
        *,
        address: str,
        port: int,
        path: str = "/ship/",
        brand: str = "Vaillant",
        model: str = "VR921",
        device_type: str = "Gateway",
        register: bool = False,
        device_id: str | None = None,
        service_prefix: str = "vr921",
        txtvers: str = "1",
        category: str | None = None,
    ) -> None:
        self.identity, self.address, self.port = identity, address, int(port)
        path = path.strip() or "/ship/"
        if not path.startswith("/"):
            path = "/" + path
        if not path.endswith("/"):
            path += "/"
        self.path, self.brand, self.model, self.device_type = path, brand, model, device_type
        self.register = bool(register)
        self.device_id = (device_id or identity.ship_id).strip()
        self.service_prefix = service_prefix.strip().lower() or "vr921"
        self.txtvers = txtvers.strip() or "1"
        self.category = (category or "").strip() or None
        self._aiozc = self._info = None

    @property
    def properties(self) -> dict[str, str]:
        props = {
            "txtvers": self.txtvers,
            "path": self.path,
            "id": self.device_id,
            "ski": self.identity.ski,
            "brand": self.brand,
            "model": self.model,
            "type": self.device_type,
            "register": "true" if self.register else "false",
        }
        if self.category is not None:
            props["cat"] = self.category
        return props

    @property
    def service_name(self) -> str:
        # Mirror the real VR921 naming shape observed in the field, without cloning its identity.
        return f"{self.service_prefix}_{self.device_id}.{self.SERVICE_TYPE}"

    @property
    def server_name(self) -> str:
        return f"{self.service_prefix}-{self.device_id}.local."


    def fingerprint(self) -> dict[str, Any]:
        return {
            "service_type": self.SERVICE_TYPE,
            "service_name": self.service_name,
            "server_name": self.server_name,
            "address": self.address,
            "port": self.port,
            "properties": dict(self.properties),
        }

    async def start(self) -> None:
        from zeroconf import ServiceInfo
        from zeroconf.asyncio import AsyncZeroconf

        if self._aiozc is not None:
            return
        info = ServiceInfo(
            self.SERVICE_TYPE,
            self.service_name,
            addresses=[socket.inet_aton(self.address)],
            port=self.port,
            properties=self.properties,
            server=self.server_name,
        )
        aiozc = AsyncZeroconf(interfaces=[self.address])
        await aiozc.async_register_service(info)
        self._aiozc, self._info = aiozc, info

    async def stop(self) -> None:
        aiozc, info = self._aiozc, self._info
        self._aiozc = self._info = None
        if aiozc is None:
            return
        try:
            if info is not None:
                await aiozc.async_unregister_service(info)
        finally:
            await aiozc.async_close()


def primary_ipv4() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("224.0.0.251", 5353))
        address = str(sock.getsockname()[0])
    finally:
        sock.close()
    if not address or address.startswith("127."):
        raise RuntimeError("could not determine LAN IPv4; pass --address explicitly")
    return address
