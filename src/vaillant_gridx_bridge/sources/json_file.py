from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..model import HeatPumpState


def _dt(value: Any) -> datetime:
    if isinstance(value, str) and value.strip():
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    return datetime.now(timezone.utc)


class JSONFileSource:
    """Read a small normalized JSON file atomically produced by any upstream system.

    Contract: {"power_w": 1234, "observed_at": "...", ...}. Missing values stay unknown.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    async def read(self) -> HeatPumpState:
        raw = await asyncio.to_thread(self.path.read_text, encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("JSON source must contain an object")
        power = data.get("power_w")
        power_w = None if power is None else float(power)
        return HeatPumpState(
            power_w=power_w,
            observed_at=_dt(data.get("observed_at")),
            compressor_running=data.get("compressor_running") if isinstance(data.get("compressor_running"), bool) else None,
            dhw_temperature_c=float(data["dhw_temperature_c"]) if data.get("dhw_temperature_c") is not None else None,
            dhw_target_c=float(data["dhw_target_c"]) if data.get("dhw_target_c") is not None else None,
            operating_mode=str(data["operating_mode"]) if data.get("operating_mode") is not None else None,
            source="json-file",
        )

    async def close(self) -> None:
        return None
