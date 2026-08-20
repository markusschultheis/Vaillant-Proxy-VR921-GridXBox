from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import aiohttp

from ..model import HeatPumpState


class HEMSClientSource:
    """Optional source adapter for HEMS Core's stable bearer-token client contract.

    The bridge itself does not import HEMS code. It only consumes /v1/client/entities.
    """

    def __init__(self, base_url: str, token: str, *, timeout_s: float = 5.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = aiohttp.ClientTimeout(total=timeout_s)
        self._session: aiohttp.ClientSession | None = None

    async def _client(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=self.timeout)
        return self._session

    @staticmethod
    def _entity(entities: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
        return next((item for item in entities if item.get("key") == key), None)

    async def read(self) -> HeatPumpState:
        session = await self._client()
        headers = {"Authorization": f"Bearer {self.token}"}
        async with session.get(f"{self.base_url}/v1/client/entities", headers=headers) as response:
            if response.status != 200:
                text = await response.text()
                raise RuntimeError(f"HEMS client API returned HTTP {response.status}: {text[:160]}")
            payload = await response.json()
        entities = payload.get("entities")
        if not isinstance(entities, list):
            raise ValueError("HEMS client response has no entities list")
        hp = self._entity(entities, "site.heat_pump_load_w")
        value = hp.get("value") if isinstance(hp, dict) and hp.get("available", True) else None
        power_w = float(value) if value is not None else None

        compressor: bool | None = None
        mode: str | None = None
        dhw_temp: float | None = None
        for item in entities:
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
            metric = attrs.get("metric")
            if metric == "compressor_state" and item.get("available", True):
                state = str(item.get("value") or "").casefold()
                if state in {"running", "on", "active"}:
                    compressor = True
                elif state in {"standby", "off", "inactive"}:
                    compressor = False
            elif metric == "operating_mode" and item.get("available", True) and mode is None:
                mode = str(item.get("value"))
            elif metric == "dhw_temperature_c" and item.get("available", True) and dhw_temp is None:
                try:
                    dhw_temp = float(item.get("value"))
                except (TypeError, ValueError):
                    pass

        timestamp = payload.get("timestamp")
        observed = datetime.now(timezone.utc)
        if isinstance(timestamp, str):
            try:
                observed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            except ValueError:
                pass
        return HeatPumpState(
            power_w=power_w,
            observed_at=observed,
            compressor_running=compressor,
            dhw_temperature_c=dhw_temp,
            operating_mode=mode,
            source="hems-client",
        )

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
