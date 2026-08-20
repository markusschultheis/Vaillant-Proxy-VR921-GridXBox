from __future__ import annotations

from ..model import HeatPumpState, utc_now


class StaticSource:
    def __init__(self, power_w: float) -> None:
        if power_w < 0:
            raise ValueError("power_w must be non-negative")
        self.power_w = float(power_w)

    async def read(self) -> HeatPumpState:
        return HeatPumpState(power_w=self.power_w, observed_at=utc_now(), source="static")

    async def close(self) -> None:
        return None
