from __future__ import annotations

import asyncio

from .config import Config, source_secret
from .eebus.client import GridBoxShipClient
from .eebus.identity import IdentityStore
from .eebus.mdns import Advertiser, PeerDirectory, primary_ipv4
from .eebus.server import ShipHeatPumpServer
from .eebus.spine_app import HeatPumpSpineApplication
from .recorder import EventRecorder
from .sources import HEMSClientSource, JSONFileSource, StaticSource


class Bridge:
    def __init__(self, config: Config) -> None:
        self.config = config
        identity_store = IdentityStore(config.state_dir / "identity")
        self.identity = (
            identity_store.load_existing()
            if config.require_existing_identity
            else identity_store.initialize()
        )
        if config.expected_ski and self.identity.ski != config.expected_ski:
            raise RuntimeError(
                f"frozen bridge SKI mismatch: expected {config.expected_ski}, got {self.identity.ski}"
            )
        if config.expected_ship_id and self.identity.ship_id != config.expected_ship_id:
            raise RuntimeError(
                f"frozen bridge SHIP-ID mismatch: expected {config.expected_ship_id}, got {self.identity.ship_id}"
            )
        self.recorder = EventRecorder(config.state_dir / "events.jsonl")
        self.directory = PeerDirectory(exclude_ski=self.identity.ski)
        address = primary_ipv4() if config.address == "auto" else config.address
        self.advertiser = Advertiser(
            self.identity,
            address=address,
            port=config.port,
            path=config.mdns_path,
            brand=config.manufacturer,
            model=config.model,
            device_type=config.mdns_device_type,
            register=config.mdns_register,
            device_id=config.mdns_device_id,
            service_prefix=config.mdns_service_prefix,
            txtvers=config.mdns_txtvers,
            category=config.mdns_category,
        )
        self.application = HeatPumpSpineApplication(
            local_device_address=self.identity.device_address,
            recorder=self.recorder,
            manufacturer=config.manufacturer,
            model=config.model,
            appliance_model=config.appliance_model,
            phase=config.phase,
        )
        self.server = ShipHeatPumpServer(
            identity=self.identity, application=self.application,
            peer_resolver=self.directory.by_host, allowed_peer_ski=config.gridbox_ski,
            recorder=self.recorder, port=config.port,
        )
        self.gridbox_client = GridBoxShipClient(
            identity=self.identity, application=self.application,
            peer_resolver=self.directory.by_ski, allowed_peer_ski=config.gridbox_ski,
            recorder=self.recorder, retry_s=config.pairing_retry_s,
        )
        self.source = self._source()
        self.stop_event = asyncio.Event()

    def _source(self):
        c = self.config
        if c.source_kind == "hems-client":
            token = source_secret(c)
            if not c.hems_url or not token:
                raise ValueError(f"hems-client requires source.hems_url and ${c.hems_token_env}")
            return HEMSClientSource(c.hems_url, token)
        if c.source_kind == "json-file":
            if c.json_file is None:
                raise ValueError("json-file requires source.json_file")
            return JSONFileSource(c.json_file)
        if c.source_kind == "static":
            return StaticSource(c.static_power_w)
        raise ValueError(f"unsupported source.kind {c.source_kind!r}")

    async def _poll_source(self) -> None:
        while not self.stop_event.is_set():
            try:
                state = await self.source.read()
                self.application.update_state(state)
            except Exception as exc:
                self.recorder.write("source_error", {"error": type(exc).__name__, "message": str(exc)[:240]})
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=self.config.poll_interval_s)
            except asyncio.TimeoutError:
                pass

    async def run(self) -> None:
        await self.directory.async_start()
        await self.advertiser.start()
        await self.server.start()
        poll = asyncio.create_task(self._poll_source(), name="vgb-source")
        outbound = None
        if self.config.gridbox_connect_mode == "inbound_and_outbound":
            outbound = asyncio.create_task(
                self.gridbox_client.run(self.stop_event), name="vgb-gridbox-outbound"
            )
        else:
            self.recorder.write(
                "gridbox_outbound_disabled",
                {"reason": "pairing_direction_isolation", "mode": self.config.gridbox_connect_mode},
            )
        self.recorder.write("mdns_advertisement", self.advertiser.fingerprint())
        self.recorder.write("bridge_started", {"ski": self.identity.ski, "ship_id": self.identity.ship_id, "address": self.advertiser.address, "port": self.config.port, "service_name": self.advertiser.service_name, "server_name": self.advertiser.server_name, "authority": "telemetry_only", "gridbox_connect_mode": self.config.gridbox_connect_mode, "mdns_register": self.config.mdns_register})
        try:
            await self.stop_event.wait()
        finally:
            poll.cancel()
            tasks = [poll]
            if outbound is not None:
                outbound.cancel()
                tasks.append(outbound)
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.server.stop()
            await self.advertiser.stop()
            await self.directory.async_stop()
            await self.source.close()

    def stop(self) -> None:
        self.stop_event.set()
