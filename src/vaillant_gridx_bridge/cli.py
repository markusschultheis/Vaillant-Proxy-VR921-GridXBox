from __future__ import annotations

import argparse
import asyncio
import json
import signal
import time
from pathlib import Path

from . import __version__
from .bridge import Bridge
from .config import load_config
from .eebus.identity import IdentityStore
from .eebus.mdns import PeerDirectory


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="vaillant-gridx-bridge")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)
    d = sub.add_parser("discover", help="passively list local _ship._tcp peers")
    d.add_argument("--seconds", type=float, default=5.0)
    i = sub.add_parser("identity", help="create/show this bridge's stable SHIP identity")
    i.add_argument("--state-dir", type=Path, default=Path("./state"))
    r = sub.add_parser("run", help="run telemetry-only bridge")
    r.add_argument("--config", type=Path, default=Path("config.toml"))
    fp = sub.add_parser("fingerprint", help="show the exact Vaillant mDNS scanner fingerprint")
    fp.add_argument("--config", type=Path, default=Path("config.toml"))
    st = sub.add_parser("status", help="show frozen identity and last GridX pairing state")
    st.add_argument("--state-dir", type=Path, default=Path("./state"))
    return p


def _discover(seconds: float) -> int:
    directory = PeerDirectory()
    directory.start()
    try:
        time.sleep(max(0.5, seconds))
        peers = [p.__dict__ if hasattr(p, "__dict__") else {
            "name": p.name, "host": p.host, "port": p.port, "ski": p.ski,
            "ship_id": p.ship_id, "brand": p.brand, "model": p.model,
            "device_type": p.device_type, "path": p.path,
            "register": p.register, "txtvers": p.txtvers,
        } for p in directory.list()]
        print(json.dumps({"service": "_ship._tcp.local.", "peers": peers}, indent=2))
        return 0
    finally:
        directory.stop()



def _fingerprint(config_path: Path) -> int:
    from .eebus.mdns import Advertiser, primary_ipv4

    config = load_config(config_path)
    store = IdentityStore(config.state_dir / "identity")
    identity = store.load_existing() if config.require_existing_identity else store.initialize()
    address = primary_ipv4() if config.address == "auto" else config.address
    adv = Advertiser(
        identity, address=address, port=config.port, path=config.mdns_path,
        brand=config.manufacturer, model=config.model, device_type=config.mdns_device_type,
        register=config.mdns_register, device_id=config.mdns_device_id,
        service_prefix=config.mdns_service_prefix, txtvers=config.mdns_txtvers,
        category=config.mdns_category,
    )
    print(json.dumps({"identity": {"ski": identity.ski, "ship_id": identity.ship_id},
                      "scanner_fingerprint": adv.fingerprint()}, indent=2))
    return 0


def _status(state_dir: Path) -> int:
    identity_dir = state_dir / "identity"
    try:
        identity = IdentityStore(identity_dir).load_existing()
        identity_data = {"ski": identity.ski, "ship_id": identity.ship_id}
    except Exception as exc:
        identity_data = {"error": str(exc)}

    event_path = state_dir / "events.jsonl"
    last_relevant = None
    last_connected = None
    last_pending = None
    last_not_approved = None
    if event_path.exists():
        for line in event_path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = str(event.get("kind", ""))
            if kind.startswith("gridbox_") or kind.startswith("ship_"):
                last_relevant = event
            if kind in {"gridbox_ship_connected", "ship_connected"}:
                last_connected = event
            elif kind in {"gridbox_ship_pairing_pending", "ship_pairing_pending"}:
                last_pending = event
            elif kind == "gridbox_pairing_not_approved":
                last_not_approved = event

    candidates = [e for e in (last_connected, last_pending, last_not_approved) if e]
    latest = max(candidates, key=lambda e: e.get("timestamp", "")) if candidates else None
    state = "not_started"
    action = None
    if latest:
        kind = latest.get("kind")
        if kind in {"gridbox_ship_connected", "ship_connected"}:
            state = "ship_connected"
        elif kind in {"gridbox_ship_pairing_pending", "ship_pairing_pending", "gridbox_pairing_not_approved"}:
            state = "waiting_for_gridx_approval"
            action = "Approve this bridge SKI in the gridX commissioning EEBUS pairing step."

    # Do not let an older pairing-pending marker hide a later handshake failure. This mattered in
    # the GridX field trace where trust advanced far enough to enter protocol negotiation and then
    # the role-specific SHIP handshake failed.
    if (
        last_relevant
        and last_relevant.get("kind") in {"ship_error", "gridbox_ship_error", "gridbox_pairing_not_approved"}
        and (latest is None or last_relevant.get("timestamp", "") >= latest.get("timestamp", ""))
    ):
        kind = last_relevant.get("kind")
        if kind == "gridbox_pairing_not_approved":
            state = "waiting_for_gridx_approval"
            action = "Approve this bridge SKI in the gridX commissioning EEBUS pairing step."
        else:
            state = "ship_handshake_error"
            action = "Inspect last_relevant_event; retry pairing after correcting the SHIP handshake."

    print(json.dumps({
        "identity": identity_data,
        "pairing_state": state,
        "action": action,
        "last_relevant_event": last_relevant,
    }, indent=2))
    return 0


async def _run(config_path: Path) -> int:
    bridge = Bridge(load_config(config_path))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, bridge.stop)
        except NotImplementedError:
            pass
    print(json.dumps({
        "status": "starting",
        "version": __version__,
        "ski": bridge.identity.ski,
        "ship_id": bridge.identity.ship_id,
        "source": bridge.config.source_kind,
        "gridbox_ski": bridge.config.gridbox_ski,
        "authority": "telemetry_only_shadow_control",
        "gridbox_connect_mode": bridge.config.gridbox_connect_mode,
    }, indent=2))
    await bridge.run()
    return 0


def main() -> int:
    args = _parser().parse_args()
    if args.command == "discover":
        return _discover(args.seconds)
    if args.command == "identity":
        identity = IdentityStore(args.state_dir / "identity").initialize()
        print(json.dumps({"ski": identity.ski, "ship_id": identity.ship_id, "device_address": identity.device_address}, indent=2))
        return 0
    if args.command == "run":
        return asyncio.run(_run(args.config))
    if args.command == "fingerprint":
        return _fingerprint(args.config)
    if args.command == "status":
        return _status(args.state_dir)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
