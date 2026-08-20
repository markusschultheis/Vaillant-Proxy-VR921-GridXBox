from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True, slots=True)
class SpineAddress:
    """SPINE feature address.

    ``device`` is optional because field-proven peers may omit it in destination addresses. Code
    that requires a fully-qualified remote source can call ``require_device`` explicitly.
    """

    device: str | None = None
    entity: tuple[int, ...] = ()
    feature: int | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "SpineAddress":
        raw_device = data.get("device")
        device = str(raw_device).strip() if raw_device is not None else None
        if device == "":
            device = None

        raw_entity = data.get("entity") or []
        if isinstance(raw_entity, int):
            raw_entity = [raw_entity]
        if not isinstance(raw_entity, (list, tuple)):
            raise ValueError("SPINE entity must be a list/tuple of integers")
        try:
            entity = tuple(int(part) for part in raw_entity)
        except (TypeError, ValueError) as exc:
            raise ValueError("SPINE entity must contain integers") from exc
        if any(part < 0 for part in entity):
            raise ValueError("SPINE entity parts must be non-negative")

        feature_raw = data.get("feature")
        feature = int(feature_raw) if feature_raw is not None else None
        if feature is not None and feature < 0:
            raise ValueError("SPINE feature must be non-negative")
        return cls(device=device, entity=entity, feature=feature)

    def require_device(self) -> str:
        if not self.device:
            raise ValueError("SPINE address has no device component")
        return self.device

    def to_mapping(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        if self.device:
            result["device"] = self.device
        if self.entity:
            result["entity"] = list(self.entity)
        if self.feature is not None:
            result["feature"] = self.feature
        return result
