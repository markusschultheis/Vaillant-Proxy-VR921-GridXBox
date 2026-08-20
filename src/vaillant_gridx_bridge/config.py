from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Config:
    state_dir: Path
    address: str
    port: int
    gridbox_ski: str
    source_kind: str
    poll_interval_s: float
    hems_url: str | None = None
    hems_token_env: str = "HEMS_API_TOKEN"
    json_file: Path | None = None
    static_power_w: float = 0.0
    manufacturer: str = "Vaillant"
    model: str = "VR921"
    appliance_model: str = "aroTHERM plus"
    phase: str = "a"
    require_existing_identity: bool = False
    expected_ski: str | None = None
    expected_ship_id: str | None = None
    pairing_retry_s: float = 15.0
    gridbox_connect_mode: str = "inbound_only"
    mdns_register: bool = False
    mdns_device_id: str | None = None
    mdns_service_prefix: str = "vr921"
    mdns_device_type: str = "Gateway"
    mdns_path: str = "/ship/"
    mdns_txtvers: str = "1"
    mdns_category: str | None = None


def load_config(path: Path) -> Config:
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    net = data.get("network", {})
    src = data.get("source", {})
    dev = data.get("device", {})
    ident = data.get("identity", {})
    pairing = data.get("pairing", {})
    discovery = data.get("discovery", {})
    connect_mode = str(pairing.get("connect_mode") or "inbound_only").strip().lower()
    if connect_mode not in {"inbound_only", "inbound_and_outbound"}:
        raise ValueError("pairing.connect_mode must be inbound_only or inbound_and_outbound")
    state_dir = Path(data.get("state_dir", "./state")).expanduser()
    gridbox_ski = str(net.get("gridbox_ski") or "").replace(":", "").lower()
    placeholder = any(token in gridbox_ski for token in ("replace", "placeholder", "discover"))
    if len(gridbox_ski) != 40 or placeholder:
        raise ValueError("network.gridbox_ski must be the 40-hex SKI from 'discover'")
    kind = str(src.get("kind") or "static")
    expected_ski = str(ident.get("expected_ski") or "").replace(":", "").lower() or None
    expected_ship_id = str(ident.get("expected_ship_id") or "").strip() or None
    if expected_ski is not None and (len(expected_ski) != 40 or any(c not in "0123456789abcdef" for c in expected_ski)):
        raise ValueError("identity.expected_ski must be a 40-hex SKI")
    if expected_ship_id is not None and not expected_ship_id.startswith("vgb-"):
        raise ValueError("identity.expected_ship_id must start with 'vgb-'")
    return Config(
        state_dir=state_dir,
        address=str(net.get("address") or "auto"),
        port=int(net.get("port") or 12480),
        gridbox_ski=gridbox_ski,
        source_kind=kind,
        poll_interval_s=float(src.get("poll_interval_s") or 2.0),
        hems_url=str(src.get("hems_url")) if src.get("hems_url") else None,
        hems_token_env=str(src.get("hems_token_env") or "HEMS_API_TOKEN"),
        json_file=Path(src["json_file"]).expanduser() if src.get("json_file") else None,
        static_power_w=float(src.get("static_power_w") or 0.0),
        manufacturer=str(dev.get("manufacturer") or "Vaillant"),
        model=str(dev.get("model") or "VR921"),
        appliance_model=str(dev.get("appliance_model") or "aroTHERM plus"),
        phase=str(dev.get("phase") or "a"),
        require_existing_identity=bool(ident.get("require_existing", False)),
        expected_ski=expected_ski,
        expected_ship_id=expected_ship_id,
        pairing_retry_s=max(5.0, float(pairing.get("retry_s") or 15.0)),
        gridbox_connect_mode=connect_mode,
        mdns_register=bool(discovery.get("register", False)),
        mdns_device_id=(str(discovery.get("device_id") or "").strip() or None),
        mdns_service_prefix=(str(discovery.get("service_prefix") or "vr921").strip().lower()),
        mdns_device_type=(str(discovery.get("device_type") or "Gateway").strip()),
        mdns_path=(str(discovery.get("path") or "/ship/").strip()),
        mdns_txtvers=(str(discovery.get("txtvers") or "1").strip()),
        mdns_category=(str(discovery.get("cat") or "").strip() or None),
    )


def source_secret(config: Config) -> str | None:
    return os.environ.get(config.hems_token_env)
