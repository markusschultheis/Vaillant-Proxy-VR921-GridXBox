from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class HeatPumpState:
    power_w: float | None
    observed_at: datetime
    compressor_running: bool | None = None
    dhw_temperature_c: float | None = None
    dhw_target_c: float | None = None
    operating_mode: str | None = None
    source: str = "unknown"

    def __post_init__(self) -> None:
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware")
        if self.power_w is not None and self.power_w < 0:
            raise ValueError("heat-pump consumption must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["observed_at"] = self.observed_at.isoformat()
        return data
