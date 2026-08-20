from __future__ import annotations

from typing import Protocol

from ..model import HeatPumpState


class HeatPumpSource(Protocol):
    async def read(self) -> HeatPumpState:
        ...

    async def close(self) -> None:
        ...
