from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from vaillant_gridx_bridge.eebus.addressing import SpineAddress
from vaillant_gridx_bridge.eebus.builders import MessageCounter
from vaillant_gridx_bridge.eebus.datagram import parse_spine_datagram
from vaillant_gridx_bridge.eebus.frame import decode_frame, encode_data_frame
from vaillant_gridx_bridge.eebus.identity import IdentityStore
from vaillant_gridx_bridge.eebus.spine_app import HeatPumpSpineApplication
from vaillant_gridx_bridge.model import HeatPumpState
from vaillant_gridx_bridge.recorder import EventRecorder
from vaillant_gridx_bridge.sources.json_file import JSONFileSource


def request(command, *, classifier="read", destination=None, counter=7):
    return {
        "data": {
            "header": {"protocolId": "ee1.0"},
            "payload": {
                "datagram": {
                    "header": {
                        "specificationVersion": "1.3.0",
                        "addressSource": {"device": "d:gridbox", "entity": [0], "feature": 0},
                        "addressDestination": destination or {"entity": [0], "feature": 0},
                        "msgCounter": counter,
                        "cmdClassifier": classifier,
                    },
                    "payload": {"cmd": [command]},
                }
            },
        }
    }


def app(tmp_path: Path) -> HeatPumpSpineApplication:
    return HeatPumpSpineApplication(
        local_device_address="d:_i:1_vgb-test",
        recorder=EventRecorder(tmp_path / "events.jsonl"),
    )


def test_identity_is_stable_and_own(tmp_path: Path):
    store = IdentityStore(tmp_path / "identity")
    first = store.initialize()
    second = store.initialize()
    assert first.ski == second.ski
    assert first.ship_id.startswith("vgb-")
    assert len(first.ski) == 40
    assert (tmp_path / "identity" / "ship-key.pem").exists()


@pytest.mark.asyncio
async def test_json_source_keeps_unknown_distinct_from_zero(tmp_path: Path):
    path = tmp_path / "hp.json"
    path.write_text(json.dumps({"power_w": None, "observed_at": "2026-08-17T12:00:00+00:00"}))
    source = JSONFileSource(path)
    state = await source.read()
    assert state.power_w is None
    path.write_text(json.dumps({"power_w": 0, "observed_at": "2026-08-17T12:00:01+00:00"}))
    state = await source.read()
    assert state.power_w == 0.0


def test_spine_discovery_advertises_heatpump_compressor_and_mpc(tmp_path: Path):
    application = app(tmp_path)
    datagram = parse_spine_datagram(request({"nodeManagementDetailedDiscoveryData": {}}))
    assert datagram is not None
    response = application.handle(datagram, MessageCounter())
    discovery = response["datagram"]["payload"]["cmd"][0]["nodeManagementDetailedDiscoveryData"]
    entity_types = [x["description"]["entityType"] for x in discovery["entityInformation"]]
    assert "HeatPumpAppliance" in entity_types
    assert "Compressor" in entity_types
    feature_types = [x["description"]["featureType"] for x in discovery["featureInformation"]]
    assert "Measurement" in feature_types
    assert "ElectricalConnection" in feature_types


def test_mpc_power_read_uses_real_state_and_never_fabricates_zero(tmp_path: Path):
    application = app(tmp_path)
    counter = MessageCounter()
    read = parse_spine_datagram(request({"measurementListData": {}}, destination={"entity": [3, 1], "feature": 11}))
    assert read is not None
    response = application.handle(read, counter)
    values = response["datagram"]["payload"]["cmd"][0]["measurementListData"]["measurementData"]
    assert values == []

    application.update_state(HeatPumpState(power_w=1876.4, observed_at=datetime.now(timezone.utc), source="test"))
    response = application.handle(read, counter)
    item = response["datagram"]["payload"]["cmd"][0]["measurementListData"]["measurementData"][0]
    assert item["measurementId"] == 9
    assert item["value"] == {"number": 18764, "scale": -1}


def test_measurement_subscription_creates_notify_and_write_is_blocked(tmp_path: Path):
    application = app(tmp_path)
    counter = MessageCounter()
    call = parse_spine_datagram(request({
        "nodeManagementSubscriptionRequestCall": {
            "subscriptionRequest": {
                "clientAddress": {"device": "d:gridbox", "entity": [2], "feature": 4},
                "serverAddress": {"device": "d:_i:1_vgb-test", "entity": [3, 1], "feature": 11},
                "serverFeatureType": "Measurement",
            }
        }
    }, classifier="call"))
    assert call is not None
    result = application.handle(call, counter)
    assert result["datagram"]["payload"]["cmd"][0]["resultData"]["errorNumber"] == 0
    application.update_state(HeatPumpState(power_w=1234.0, observed_at=datetime.now(timezone.utc), source="test"))
    notifications = application.notifications(counter)
    assert len(notifications) == 1
    assert notifications[0]["datagram"]["header"]["cmdClassifier"] == "notify"
    assert notifications[0]["datagram"]["header"]["addressDestination"]["device"] == "d:gridbox"

    write = parse_spine_datagram(request({"setpointListData": {"setpointData": []}}, classifier="write"))
    assert write is not None
    blocked = application.handle(write, counter)
    assert blocked["datagram"]["payload"]["cmd"][0]["resultData"]["errorNumber"] != 0


def test_ship_data_codec_roundtrip_spine_response(tmp_path: Path):
    application = app(tmp_path)
    req = parse_spine_datagram(request({"measurementDescriptionListData": {}}, destination={"entity": [3, 1], "feature": 11}))
    assert req is not None
    response = application.handle(req, MessageCounter())
    frame = decode_frame(encode_data_frame(response))
    parsed = parse_spine_datagram(frame.payload)
    assert parsed is not None
    assert "measurementDescriptionListData" in parsed.first_command


def test_vr921_advertiser_identity_shape(tmp_path: Path):
    from vaillant_gridx_bridge.eebus.mdns import Advertiser

    identity = IdentityStore(tmp_path / "identity").initialize()
    adv = Advertiser(identity, address="192.0.2.10", port=12480)
    assert adv.service_name == f"vr921_{identity.ship_id}._ship._tcp.local."
    assert adv.server_name == f"vr921-{identity.ship_id}.local."
    assert adv.properties["brand"] == "Vaillant"
    assert adv.properties["model"] == "VR921"
    assert adv.properties["type"] == "Gateway"
    assert adv.properties["ski"] == identity.ski
    assert adv.properties["register"] == "false"
    assert adv.properties["txtvers"] == "1"
    assert adv.properties["path"] == "/ship/"
    assert adv.properties["id"] == identity.ship_id
    assert adv.fingerprint()["service_name"] == adv.service_name


def test_config_rejects_unreplaced_gridbox_ski(tmp_path: Path):
    from vaillant_gridx_bridge.config import load_config

    cfg = tmp_path / "config.toml"
    cfg.write_text('''
state_dir = "./state"
[network]
address = "auto"
port = 12480
gridxbox_ski = ""
gridbox_ski = "REPLACE_WITH_DISCOVERED_GRIDBOX_SKI"
[source]
kind = "static"
static_power_w = 1234
''')
    with pytest.raises(ValueError, match="40-hex SKI"):
        load_config(cfg)


def test_peer_directory_keeps_multiple_ship_services_on_same_host():
    from vaillant_gridx_bridge.eebus.mdns import PeerDirectory, ShipPeer

    directory = PeerDirectory()
    directory._remember(ShipPeer(
        name="HEMS-Core._ship._tcp.local.", host="192.0.2.10", port=4712,
        ski="a" * 40, ship_id="hems", brand="HEMS Core", model="HEMS",
        device_type="EnergyManagementSystem",
    ))
    directory._remember(ShipPeer(
        name="vr921_vgb-test._ship._tcp.local.", host="192.0.2.10", port=12480,
        ski="b" * 40, ship_id="vgb-test", brand="Vaillant", model="VR921",
        device_type="Gateway",
    ))

    peers = directory.list()
    assert len(peers) == 2
    assert {peer.port for peer in peers} == {4712, 12480}
    assert {peer.ski for peer in peers} == {"a" * 40, "b" * 40}


def test_peer_directory_can_resolve_gridbox_by_ski():
    from vaillant_gridx_bridge.eebus.mdns import PeerDirectory, ShipPeer

    directory = PeerDirectory()
    peer = ShipPeer(
        name="gridX gridBox._ship._tcp.local.", host="192.0.2.20", port=52062,
        ski="e" * 40, ship_id="gridX-gridBox-test", brand=None, model=None,
        device_type=None, path="/ship/",
    )
    directory._remember(peer)
    assert directory.by_ski("e" * 40) == peer
    assert directory.by_ski("f" * 40) is None


@pytest.mark.asyncio
async def test_active_gridbox_ship_client_completes_handshake_and_answers_spine(tmp_path: Path):
    import socket

    from websockets.asyncio.server import serve

    from vaillant_gridx_bridge.eebus.client import GridBoxShipClient
    from vaillant_gridx_bridge.eebus.frame import (
        ShipFrameType,
        decode_frame,
        encode_connection_mode_init,
        encode_control_frame,
        encode_data_frame,
        is_connection_mode_init,
    )
    from vaillant_gridx_bridge.eebus.identity import IdentityStore
    from vaillant_gridx_bridge.eebus.mdns import ShipPeer
    from vaillant_gridx_bridge.eebus.server import server_ssl_context

    bridge_identity = IdentityStore(tmp_path / "bridge-id").initialize()
    gridbox_identity = IdentityStore(tmp_path / "gridbox-id").initialize(common_name="gridBox")
    application = HeatPumpSpineApplication(
        local_device_address=bridge_identity.device_address,
        recorder=EventRecorder(tmp_path / "app-events.jsonl"),
    )
    application.update_state(
        HeatPumpState(power_w=1234.0, observed_at=datetime.now(timezone.utc), source="test")
    )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    got_spine_response = asyncio.Event()

    async def fake_gridbox(ws):
        raw = await ws.recv()
        assert is_connection_mode_init(raw)
        await ws.send(encode_connection_mode_init())

        hello = decode_frame(await ws.recv())
        assert "connectionHello" in hello.payload
        await ws.send(encode_control_frame({"connectionHello": {"phase": "ready", "waiting": 60000}}))

        announce = decode_frame(await ws.recv())
        assert "messageProtocolHandshake" in announce.payload
        await ws.send(encode_control_frame({
            "messageProtocolHandshake": {
                "handshakeType": "select",
                "version": {"major": 1, "minor": 0},
                "formats": {"format": ["JSON-UTF8"]},
            }
        }))

        select = decode_frame(await ws.recv())
        pin_from_bridge = decode_frame(await ws.recv())
        assert select.payload["messageProtocolHandshake"]["handshakeType"] == "select"
        assert pin_from_bridge.payload["connectionPinState"]["pinState"] == "none"
        await ws.send(encode_control_frame({"connectionPinState": {"pinState": "none"}}))

        access_request = decode_frame(await ws.recv())
        assert "accessMethodsRequest" in access_request.payload
        await ws.send(encode_control_frame({"accessMethodsRequest": {}}))
        local_access = decode_frame(await ws.recv())
        assert local_access.payload["accessMethods"]["id"] == bridge_identity.ship_id
        await ws.send(encode_control_frame({"accessMethods": {"id": "gridX-gridBox-test"}}))

        req = request(
            {"measurementListData": {}},
            destination={"device": bridge_identity.device_address, "entity": [3, 1], "feature": 11},
            counter=99,
        )
        await ws.send(encode_data_frame(req["data"]["payload"]))
        response = decode_frame(await ws.recv())
        assert response.frame_type is ShipFrameType.DATA
        parsed = parse_spine_datagram(response.payload)
        assert parsed is not None
        values = parsed.first_command["measurementListData"]["measurementData"]
        assert values[0]["value"] == {"number": 12340, "scale": -1}
        got_spine_response.set()
        await ws.close()

    async with serve(
        fake_gridbox,
        "127.0.0.1",
        port,
        ssl=server_ssl_context(gridbox_identity),
        subprotocols=["ship"],
        ping_interval=None,
    ):
        peer = ShipPeer(
            name="gridbox._ship._tcp.local.", host="127.0.0.1", port=port,
            ski=gridbox_identity.ski, ship_id="gridX-gridBox-test", brand=None,
            model=None, device_type=None, path="/ship/",
        )
        client = GridBoxShipClient(
            identity=bridge_identity,
            application=application,
            peer_resolver=lambda ski: peer if ski == gridbox_identity.ski else None,
            allowed_peer_ski=gridbox_identity.ski,
            recorder=EventRecorder(tmp_path / "client-events.jsonl"),
            retry_s=1,
        )
        await client.run_once()

    assert got_spine_response.is_set()


def test_identity_load_existing_refuses_to_regenerate(tmp_path: Path):
    store = IdentityStore(tmp_path / "identity")
    with pytest.raises(RuntimeError, match="frozen SHIP identity is missing"):
        store.load_existing()
    generated = store.initialize()
    loaded = store.load_existing()
    assert loaded.ski == generated.ski
    assert loaded.ship_id == generated.ship_id


def test_field_config_requires_existing_identity_without_baking_a_lost_keypair():
    from vaillant_gridx_bridge.config import load_config

    config_path = Path(__file__).parents[1] / "runtime" / "config.toml"
    cfg = load_config(config_path)
    assert cfg.require_existing_identity is True
    assert cfg.expected_ski is None
    assert cfg.expected_ship_id is None
    assert cfg.mdns_register is False
    assert cfg.mdns_service_prefix == "vr921"
    assert cfg.mdns_device_type == "Gateway"
    assert cfg.mdns_path == "/ship/"
    assert cfg.mdns_txtvers == "1"
    assert cfg.gridbox_ski == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

def test_access_methods_include_mdns_reverse_capability():
    from vaillant_gridx_bridge.eebus.handshake import ShipHandshakeEngine

    engine = ShipHandshakeEngine("vgb-test")
    engine.start()
    engine.observe({"connectionHello": {"phase": "ready", "waiting": 60000}})
    engine.observe({
        "messageProtocolHandshake": {
            "handshakeType": "select",
            "version": {"major": 1, "minor": 0},
            "formats": {"format": ["JSON-UTF8"]},
        }
    })
    engine.observe({"connectionPinState": {"pinState": "none"}})
    step = engine.observe({"accessMethodsRequest": {}})
    access = step.outbound[0]["accessMethods"]
    assert access["id"] == "vgb-test"
    assert access["dnsSd_mDns"] == {}


@pytest.mark.asyncio
async def test_gridbox_pending_can_become_ready_on_same_ship_session(tmp_path: Path):
    from vaillant_gridx_bridge.eebus.client import GridBoxShipClient
    from vaillant_gridx_bridge.eebus.frame import decode_frame, encode_control_frame

    bridge_identity = IdentityStore(tmp_path / "bridge-id-pending").initialize()
    application = HeatPumpSpineApplication(
        local_device_address=bridge_identity.device_address,
        recorder=EventRecorder(tmp_path / "app-pending-events.jsonl"),
    )

    class FakeWebSocket:
        def __init__(self):
            self.incoming = [
                encode_control_frame({"connectionHello": {"phase": "pending", "waiting": 1000}}),
                encode_control_frame({"connectionHello": {"phase": "ready", "waiting": 60000}}),
                encode_control_frame({
                    "messageProtocolHandshake": {
                        "handshakeType": "select",
                        "version": {"major": 1, "minor": 0},
                        "formats": {"format": ["JSON-UTF8"]},
                    }
                }),
                encode_control_frame({"connectionPinState": {"pinState": "none"}}),
                encode_control_frame({"accessMethodsRequest": {}}),
                encode_control_frame({"accessMethods": {"id": "gridX-gridBox-test", "dnsSd_mDns": {}}}),
            ]
            self.sent = []

        async def recv(self):
            return self.incoming.pop(0)

        async def send(self, payload):
            self.sent.append(payload)

    client = GridBoxShipClient(
        identity=bridge_identity,
        application=application,
        peer_resolver=lambda ski: None,
        allowed_peer_ski="e" * 40,
        recorder=EventRecorder(tmp_path / "client-pending-events.jsonl"),
        retry_s=15,
    )
    ws = FakeWebSocket()
    remote_id = await client._handshake(ws)
    assert remote_id == "gridX-gridBox-test"
    sent = [decode_frame(item).payload for item in ws.sent]
    # Our local side stays READY while the gridBox is pending; once it changes to READY the
    # protocol handshake proceeds automatically without reconnecting.
    assert sent[0]["connectionHello"]["phase"] == "ready"
    assert any("messageProtocolHandshake" in item for item in sent)
    assert any("connectionPinState" in item for item in sent)
    access = next(item["accessMethods"] for item in sent if "accessMethods" in item)
    assert access["dnsSd_mDns"] in ({}, [])


def test_vr921_advertiser_can_preserve_identity_while_using_explicit_scanner_id(tmp_path: Path):
    from vaillant_gridx_bridge.eebus.mdns import Advertiser

    identity = IdentityStore(tmp_path / "identity").initialize()
    adv = Advertiser(
        identity, address="192.0.2.10", port=12480, device_id="lab-device-1",
        service_prefix="vr921", register=False,
    )
    assert adv.properties["ski"] == identity.ski
    assert adv.properties["id"] == "lab-device-1"
    assert adv.service_name == "vr921_lab-device-1._ship._tcp.local."
    assert adv.server_name == "vr921-lab-device-1.local."


@pytest.mark.asyncio
async def test_inbound_gridbox_pending_can_become_ready_on_same_ship_session(tmp_path: Path):
    from vaillant_gridx_bridge.eebus.frame import decode_frame, encode_control_frame
    from vaillant_gridx_bridge.eebus.server import ShipHeatPumpServer

    bridge_identity = IdentityStore(tmp_path / "bridge-id-inbound-pending").initialize()
    application = HeatPumpSpineApplication(
        local_device_address=bridge_identity.device_address,
        recorder=EventRecorder(tmp_path / "app-inbound-pending-events.jsonl"),
    )
    recorder = EventRecorder(tmp_path / "server-pending-events.jsonl")

    class FakeWebSocket:
        def __init__(self):
            self.incoming = [
                encode_control_frame({"connectionHello": {"phase": "ready", "waiting": 60000}}),
                encode_control_frame({
                    "messageProtocolHandshake": {
                        "handshakeType": "announceMax",
                        "version": {"major": 1, "minor": 0},
                        "formats": {"format": ["JSON-UTF8"]},
                    }
                }),
                encode_control_frame({
                    "messageProtocolHandshake": {
                        "handshakeType": "select",
                        "version": {"major": 1, "minor": 0},
                        "formats": {"format": ["JSON-UTF8"]},
                    }
                }),
                encode_control_frame({"connectionPinState": {"pinState": "none"}}),
                encode_control_frame({"accessMethodsRequest": {}}),
                encode_control_frame({
                    "accessMethods": {"id": "gridX-gridBox-test", "dnsSd_mDns": {}}
                }),
            ]
            self.sent = []

        async def recv(self):
            return self.incoming.pop(0)

        async def send(self, payload):
            self.sent.append(payload)

    server = ShipHeatPumpServer(
        identity=bridge_identity,
        application=application,
        peer_resolver=lambda host: None,
        allowed_peer_ski="e" * 40,
        recorder=recorder,
    )
    ws = FakeWebSocket()
    remote_id = await server._handshake(
        ws, {"connectionHello": {"phase": "pending", "waiting": 1000}}
    )
    assert remote_id == "gridX-gridBox-test"
    sent = [decode_frame(item).payload for item in ws.sent]
    assert sent[0]["connectionHello"]["phase"] == "ready"
    assert not any(
        item.get("connectionHello", {}).get("phase") == "pending"
        for item in sent
    )
    protocol_tx = [
        item["messageProtocolHandshake"]["handshakeType"]
        for item in sent if "messageProtocolHandshake" in item
    ]
    assert protocol_tx == ["select"]
    assert any(item.get("connectionPinState", {}).get("pinState") == "none" for item in sent)
    events = [json.loads(line) for line in (tmp_path / "server-pending-events.jsonl").read_text().splitlines()]
    pending = [event for event in events if event["kind"] == "ship_pairing_pending"]
    assert pending
    assert pending[-1]["data"]["local_trust"] == "ready"
    assert pending[-1]["data"]["remote_trust"] == "pending"


def test_inbound_server_protocol_role_waits_for_announce_and_confirms_selection():
    from vaillant_gridx_bridge.eebus.handshake import ShipHandshakeEngine, ShipRole

    engine = ShipHandshakeEngine("vgb-test", role=ShipRole.SERVER)
    hello = engine.start()
    assert hello.outbound[0]["connectionHello"]["phase"] == "ready"

    ready = engine.observe({"connectionHello": {"phase": "ready", "waiting": 60000}})
    assert ready.outbound == ()

    proposal = engine.observe({
        "messageProtocolHandshake": {
            "handshakeType": "announceMax",
            "version": {"major": 1, "minor": 0},
            "formats": {"format": ["JSON-UTF8"]},
        }
    })
    assert proposal.outbound[0]["messageProtocolHandshake"]["handshakeType"] == "select"

    confirm = engine.observe({
        "messageProtocolHandshake": {
            "handshakeType": "select",
            "version": {"major": 1, "minor": 0},
            "formats": {"format": ["JSON-UTF8"]},
        }
    })
    assert confirm.outbound[0]["connectionPinState"]["pinState"] == "none"


def test_inbound_control_trace_contains_protocol_metadata(tmp_path: Path):
    from vaillant_gridx_bridge.eebus.frame import decode_frame, encode_control_frame
    from vaillant_gridx_bridge.eebus.server import ShipHeatPumpServer

    bridge_identity = IdentityStore(tmp_path / "bridge-id-trace").initialize()
    application = HeatPumpSpineApplication(
        local_device_address=bridge_identity.device_address,
        recorder=EventRecorder(tmp_path / "app-trace-events.jsonl"),
    )
    recorder = EventRecorder(tmp_path / "server-trace-events.jsonl")

    class FakeWebSocket:
        def __init__(self):
            self.incoming = [
                encode_control_frame({
                    "messageProtocolHandshake": {
                        "handshakeType": "announceMax",
                        "version": {"major": 1, "minor": 0},
                        "formats": {"format": ["JSON-UTF8"]},
                    }
                }),
                encode_control_frame({
                    "messageProtocolHandshake": {
                        "handshakeType": "select",
                        "version": {"major": 1, "minor": 0},
                        "formats": {"format": ["JSON-UTF8"]},
                    }
                }),
                encode_control_frame({"connectionPinState": {"pinState": "none"}}),
                encode_control_frame({"accessMethodsRequest": {}}),
                encode_control_frame({"accessMethods": {"id": "gridX-gridBox-test", "dnsSd_mDns": {}}}),
            ]
            self.sent = []

        async def recv(self):
            return self.incoming.pop(0)

        async def send(self, payload):
            self.sent.append(payload)

    server = ShipHeatPumpServer(
        identity=bridge_identity, application=application, peer_resolver=lambda host: None,
        allowed_peer_ski="e" * 40, recorder=recorder,
    )
    import asyncio
    remote_id = asyncio.run(server._handshake(FakeWebSocket(), {"connectionHello": {"phase": "ready", "waiting": 60000}}))
    assert remote_id == "gridX-gridBox-test"

    events = [json.loads(line) for line in (tmp_path / "server-trace-events.jsonl").read_text().splitlines()]
    rx_protocol = [e for e in events if e["kind"] == "ship_control_rx" and e["data"]["type"] == "messageProtocolHandshake"]
    assert [e["data"]["handshake_type"] for e in rx_protocol] == ["announceMax", "select"]
    assert rx_protocol[0]["data"]["version"] == {"major": 1, "minor": 0}
    assert rx_protocol[0]["data"]["formats"] == ["JSON-UTF8"]
    tx_protocol = [e for e in events if e["kind"] == "ship_control_tx" and e["data"]["type"] == "messageProtocolHandshake"]
    assert tx_protocol[-1]["data"]["handshake_type"] == "select"



def test_advertiser_normalizes_ship_path(tmp_path: Path):
    from vaillant_gridx_bridge.eebus.mdns import Advertiser

    identity = IdentityStore(tmp_path / "identity-path").initialize()
    adv = Advertiser(identity, address="192.0.2.10", port=12480, path="ship")
    assert adv.properties["path"] == "/ship/"


def test_config_defaults_to_inbound_only_pairing(tmp_path: Path):
    from vaillant_gridx_bridge.config import load_config

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'state_dir = "./state"\n'
        '[network]\n'
        'gridbox_ski = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"\n'
        '[source]\n'
        'kind = "static"\n'
    )
    loaded = load_config(cfg)
    assert loaded.gridbox_connect_mode == "inbound_only"


def test_config_can_enable_hybrid_pairing(tmp_path: Path):
    from vaillant_gridx_bridge.config import load_config

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'state_dir = "./state"\n'
        '[network]\n'
        'gridbox_ski = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"\n'
        '[pairing]\n'
        'connect_mode = "inbound_and_outbound"\n'
        '[source]\n'
        'kind = "static"\n'
    )
    loaded = load_config(cfg)
    assert loaded.gridbox_connect_mode == "inbound_and_outbound"


def test_status_recognizes_inbound_ship_connected(tmp_path: Path, capsys):
    from vaillant_gridx_bridge.cli import _status

    identity = IdentityStore(tmp_path / "identity").initialize()
    event = {
        "timestamp": "2026-08-18T17:42:00+00:00",
        "kind": "ship_connected",
        "data": {"ski": "e" * 40, "ship_id": "gridX-gridBox-test"},
    }
    (tmp_path / "events.jsonl").write_text(json.dumps(event) + "\n")
    assert _status(tmp_path) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["identity"]["ski"] == identity.ski
    assert output["pairing_state"] == "ship_connected"


def test_vaillant_style_device_id_controls_mdns_names_only(tmp_path):
    from vaillant_gridx_bridge.eebus.identity import Identity, IdentityPaths
    from vaillant_gridx_bridge.eebus.mdns import Advertiser

    paths = IdentityPaths(certificate=tmp_path / "cert.pem", private_key=tmp_path / "key.pem")
    identity = Identity(
        ski="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        paths=paths,
        ship_id="vgb-aaaaaaaaaaaa",
    )
    device_id = "00000000000000000000000000N0"
    adv = Advertiser(
        identity=identity,
        address="192.0.2.10",
        port=12480,
        brand="Vaillant",
        model="VR921",
        register=False,
        device_id=device_id,
        service_prefix="vr921",
    )
    assert adv.service_name == f"vr921_{device_id}._ship._tcp.local."
    assert adv.server_name == f"vr921-{device_id}.local."
    assert adv.properties["id"] == device_id
    assert adv.properties["ski"] == identity.ski
    assert identity.ship_id == "vgb-aaaaaaaaaaaa"


def test_v0110_vaillant_category_is_configurable(tmp_path):
    from vaillant_gridx_bridge.config import load_config
    cfg_text = f'''\nstate_dir = "{tmp_path}"\n[network]\naddress = "127.0.0.1"\nport = 12480\ngridbox_ski = "{'e'*40}"\n[discovery]\nregister = false\nservice_prefix = "vr921"\ndevice_id = "00000000000000000000000000N0"\ndevice_type = "Gateway"\npath = "/ship/"\ntxtvers = "1"\ncat = "4"\n[source]\nkind = "static"\n'''
    p = tmp_path / "config.toml"
    p.write_text(cfg_text)
    cfg = load_config(p)
    assert cfg.mdns_category == "4"


def test_v0110_advertiser_emits_cat4(tmp_path):
    from vaillant_gridx_bridge.eebus.identity import IdentityStore
    from vaillant_gridx_bridge.eebus.mdns import Advertiser
    identity = IdentityStore(tmp_path / "identity").initialize()
    adv = Advertiser(
        identity, address="192.0.2.10", port=12480,
        brand="Vaillant", model="VR921", device_type="Gateway",
        register=False, device_id="00000000000000000000000000N0",
        service_prefix="vr921", txtvers="1", category="4",
    )
    assert adv.properties["cat"] == "4"
    assert adv.properties["model"] == "VR921"
    assert adv.properties["type"] == "Gateway"
    assert adv.properties["brand"] == "Vaillant"


def test_status_does_not_hide_later_ship_error_behind_pending(tmp_path: Path, capsys):
    from vaillant_gridx_bridge.cli import _status

    IdentityStore(tmp_path / "identity").initialize()
    events = [
        {
            "timestamp": "2026-08-18T20:17:05.703319+00:00",
            "kind": "ship_pairing_pending",
            "data": {"remote_trust": "pending"},
        },
        {
            "timestamp": "2026-08-18T20:17:05.735703+00:00",
            "kind": "ship_error",
            "data": {"error": "ShipHandshakeError", "message": "peer did not select a protocol"},
        },
    ]
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps(item) for item in events) + "\n")
    assert _status(tmp_path) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["pairing_state"] == "ship_handshake_error"
    assert output["last_relevant_event"]["kind"] == "ship_error"



def test_detailed_discovery_is_schema_strict_and_advertises_node_management(tmp_path: Path):
    application = app(tmp_path)
    datagram = parse_spine_datagram(request({"nodeManagementDetailedDiscoveryData": {}}))
    assert datagram is not None
    response = application.handle(datagram, MessageCounter())
    command = response["datagram"]["payload"]["cmd"][0]
    assert set(command) == {"nodeManagementDetailedDiscoveryData"}
    discovery = command["nodeManagementDetailedDiscoveryData"]
    device_description = discovery["deviceInformation"]["description"]
    assert device_description["networkFeatureSet"] == "gateway"
    assert device_description["lastStateChange"] == "added"
    assert "featureSet" not in device_description
    node = next(
        item["description"]
        for item in discovery["featureInformation"]
        if item["description"]["featureType"] == "NodeManagement"
    )
    functions = {item["function"] for item in node["supportedFunction"]}
    assert "nodeManagementDetailedDiscoveryData" in functions
    assert "nodeManagementUseCaseData" in functions
    assert "nodeManagementSubscriptionRequestCall" in functions


def test_detailed_discovery_wire_payload_has_no_spurious_function_sibling(tmp_path: Path):
    application = app(tmp_path)
    datagram = parse_spine_datagram(request({"nodeManagementDetailedDiscoveryData": {}}))
    assert datagram is not None
    response = application.handle(datagram, MessageCounter())
    wire = encode_data_frame(response)[1:].decode()
    assert '"networkFeatureSet":"gateway"' in wire
    assert '"lastStateChange":"added"' in wire

def test_v016_matches_field_captured_ten_entity_vr921_topology(tmp_path: Path):
    application = app(tmp_path)
    discovery = application.detailed_discovery()

    entities = {
        tuple(item["description"]["entityAddress"]["entity"]): item["description"]["entityType"]
        for item in discovery["entityInformation"]
    }
    assert entities == {
        (0,): "DeviceInformation",
        (1,): "CEM",
        (2,): "CEM",
        (3,): "HeatPumpAppliance",
        (3, 1): "Compressor",
        (4,): "DHWCircuit",
        (5,): "HeatingCircuit",
        (5, 1): "HeatingZone",
        (5, 1, 1): "HVACRoom",
        (6,): "TemperatureSensor",
    }

    features = {
        (
            tuple(item["description"]["featureAddress"]["entity"]),
            item["description"]["featureAddress"]["feature"],
        ): item["description"]["featureType"]
        for item in discovery["featureInformation"]
    }
    assert features[((3,), 4)] == "DeviceClassification"
    assert {
        feature_id: feature_type
        for ((entity, feature_id), feature_type) in features.items()
        if entity == (3, 1)
    } == {7: "ElectricalConnection", 11: "Measurement", 19: "SmartEnergyManagementPs"}
    assert {
        feature_id: feature_type
        for ((entity, feature_id), feature_type) in features.items()
        if entity == (4,)
    } == {9: "HVAC", 11: "Measurement", 18: "Setpoint"}
    assert {
        feature_id: feature_type
        for ((entity, feature_id), feature_type) in features.items()
        if entity == (5, 1, 1)
    } == {4: "DeviceClassification", 9: "HVAC", 11: "Measurement", 18: "Setpoint"}
    assert features[((6,), 11)] == "Measurement"


def test_v016_use_cases_extend_real_vaillant_signature_to_observed_single_zone(tmp_path: Path):
    application = app(tmp_path)
    infos = application.use_cases()["useCaseInformation"]
    flattened = {
        (tuple(info["address"]["entity"]), info["actor"], support["useCaseName"]): support["scenarioSupport"]
        for info in infos
        for support in info["useCaseSupport"]
    }
    assert flattened[((3,), "ControllableSystem", "limitationOfPowerConsumption")] == [1, 2, 3, 4]
    assert flattened[((3,), "IdentifiableNode", "nodeIdentification")] == [1]
    assert flattened[((3,), "MonitoredUnit", "monitoringOfPowerConsumption")] == [1, 2, 3, 4, 5]
    assert flattened[((3, 1), "Compressor", "optimizationOfSelfConsumptionByHeatPumpCompressorFlexibility")] == [1, 2]
    assert flattened[((3, 1), "MonitoredUnit", "monitoringOfPowerConsumption")] == [1]
    assert flattened[((4,), "DHW", "monitoringOfDhwTemperature")] == [1]
    assert flattened[((4,), "DHW", "configurationOfDhwTemperature")] == [1]
    assert flattened[((4,), "DHW", "configurationOfDhwSystemFunction")] == [1, 2, 3]
    assert flattened[((4,), "DHW", "monitoringOfDhwSystemFunction")] == [1, 2]
    assert flattened[((5, 1, 1), "HVACRoom", "configurationOfRoomHeatingTemperature")] == [1]
    assert flattened[((5, 1, 1), "HVACRoom", "monitoringOfRoomTemperature")] == [1]
    assert flattened[((5, 1, 1), "HeatingCircuit", "visualizationOfHeatingAreaName")] == [1]
    assert flattened[((5, 1, 1), "HeatingZone", "visualizationOfHeatingAreaName")] == [2]
    assert flattened[((6,), "OutdoorTemperatureSensor", "monitoringOfOutdoorTemperature")] == [1]
    assert len(infos) == 17

    compressor_uc = next(
        support
        for info in infos
        if tuple(info["address"]["entity"]) == (3, 1) and info["actor"] == "Compressor"
        for support in info["useCaseSupport"]
    )
    assert compressor_uc["useCaseDocumentSubRevision"] == "RC2"


def test_v016_ac_power_total_is_mpc_semantically_complete(tmp_path: Path):
    application = app(tmp_path)
    description = application.measurement_description()["measurementDescriptionData"]
    assert description == [{
        "measurementId": 9,
        "measurementType": "power",
        "commodityType": "electricity",
        "unit": "W",
        "scopeType": "acPowerTotal",
    }]
    assert application.measurement_constraints() == {"measurementConstraintsData": []}
    electrical = application.electrical_connection_description()["electricalConnectionDescriptionData"]
    assert electrical == [{
        "electricalConnectionId": 0,
        "powerSupplyType": "ac",
        "positiveEnergyDirection": "consume",
    }]
    parameter = application.electrical_description()["electricalConnectionParameterDescriptionData"][0]
    assert parameter["measurementId"] == 9
    assert parameter["parameterId"] == 9

    discovery = application.detailed_discovery()
    measurement = next(
        item["description"]
        for item in discovery["featureInformation"]
        if item["description"]["featureAddress"] == {"entity": [3, 1], "feature": 11}
    )
    functions = {item["function"] for item in measurement["supportedFunction"]}
    assert functions == {"measurementConstraintsListData", "measurementDescriptionListData", "measurementListData"}


def test_v016_dhw_hvac_and_setpoint_surface_matches_field_capture(tmp_path: Path):
    application = app(tmp_path)
    discovery = application.detailed_discovery()
    by_address = {
        (tuple(x["description"]["featureAddress"]["entity"]), x["description"]["featureAddress"]["feature"]): x["description"]
        for x in discovery["featureInformation"]
    }
    hvac = by_address[((4,), 9)]
    hvac_functions = {x["function"]: x["possibleOperations"] for x in hvac["supportedFunction"]}
    assert hvac_functions["hvacOverrunListData"] == {"read": {}, "write": {}}
    assert hvac_functions["hvacSystemFunctionListData"] == {"read": {}, "write": {}}
    assert "hvacSystemFunctionSetpointRelationListData" in hvac_functions

    setpoint = by_address[((4,), 18)]
    setpoint_functions = {x["function"]: x["possibleOperations"] for x in setpoint["supportedFunction"]}
    assert setpoint_functions["setpointListData"] == {"read": {}, "write": {}}

    counter = MessageCounter()
    read = parse_spine_datagram(request(
        {"measurementDescriptionListData": {}}, destination={"entity": [4], "feature": 11}
    ))
    assert read is not None
    reply = application.handle(read, counter)
    desc = reply["datagram"]["payload"]["cmd"][0]["measurementDescriptionListData"]["measurementDescriptionData"][0]
    assert desc["scopeType"] == "dhwTemperature"

    setpoint_read = parse_spine_datagram(request(
        {"setpointDescriptionListData": {}}, destination={"entity": [4], "feature": 18}
    ))
    assert setpoint_read is not None
    reply = application.handle(setpoint_read, counter)
    descriptions = reply["datagram"]["payload"]["cmd"][0]["setpointDescriptionListData"]["setpointDescriptionData"]
    assert any(item.get("scopeType") == "dhwTemperature" for item in descriptions)


def test_v016_room_and_outdoor_measurement_descriptions_match_field_capture(tmp_path: Path):
    application = app(tmp_path)
    assert application.measurement_description((5, 1, 1))["measurementDescriptionData"][0]["scopeType"] == "roomAirTemperature"
    assert application.measurement_description((6,))["measurementDescriptionData"][0]["scopeType"] == "outsideAirTemperature"
    assert application.classification_user_data((5, 1))["userLabel"] == "Heizkreis"


def test_v016_smart_energy_feature_is_discoverable_readable_and_write_blocked(tmp_path: Path):
    application = app(tmp_path)
    discovery = application.detailed_discovery()
    sem = next(
        item["description"]
        for item in discovery["featureInformation"]
        if item["description"]["featureType"] == "SmartEnergyManagementPs"
    )
    assert sem["featureAddress"] == {"entity": [3, 1], "feature": 19}
    functions = {item["function"]: item["possibleOperations"] for item in sem["supportedFunction"]}
    assert functions == {"smartEnergyManagementPsData": {"read": {}, "write": {}}}

    counter = MessageCounter()
    read = parse_spine_datagram(request(
        {"smartEnergyManagementPsData": {}}, destination={"entity": [3, 1], "feature": 19}
    ))
    assert read is not None
    reply = application.handle(read, counter)
    data = reply["datagram"]["payload"]["cmd"][0]["smartEnergyManagementPsData"]
    assert data["nodeScheduleInformation"]["alternativesCount"] == 0

    write = parse_spine_datagram(request(
        {"smartEnergyManagementPsData": {"alternatives": []}}, classifier="write", destination={"entity": [3, 1], "feature": 19}
    ))
    assert write is not None
    blocked = application.handle(write, counter)
    assert blocked["datagram"]["payload"]["cmd"][0]["resultData"]["errorNumber"] != 0
    assert '"kind":"shadow_control_blocked"' in (tmp_path / "events.jsonl").read_text()


def test_v016_all_advertised_application_writes_remain_fail_closed(tmp_path: Path):
    application = app(tmp_path)
    counter = MessageCounter()
    for destination, command in [
        ({"entity": [4], "feature": 9}, {"hvacSystemFunctionListData": {"hvacSystemFunctionData": []}}),
        ({"entity": [4], "feature": 18}, {"setpointListData": {"setpointData": []}}),
        ({"entity": [5, 1, 1], "feature": 9}, {"hvacSystemFunctionListData": {"hvacSystemFunctionData": []}}),
        ({"entity": [5, 1, 1], "feature": 18}, {"setpointListData": {"setpointData": []}}),
    ]:
        write = parse_spine_datagram(request(command, classifier="write", destination=destination))
        assert write is not None
        response = application.handle(write, counter)
        assert response["datagram"]["payload"]["cmd"][0]["resultData"]["errorNumber"] != 0


def test_release_version_is_consistent_across_runtime_artifacts():
    import tomllib
    from vaillant_gridx_bridge import __version__

    root = Path(__file__).parents[1]
    assert __version__ == "0.1.21"
    project = tomllib.loads((root / "pyproject.toml").read_text())
    assert project["project"]["version"] == "0.1.21"
    assert "vaillant-gridx-bridge==0.1.21" in (root / "Dockerfile").read_text()
    assert "vaillant-gridx-bridge:0.1.21" in (root / "compose.yaml").read_text()
    assert "vaillant-gridx-bridge:0.1.21" in (root / "docker-compose.yml").read_text()


@pytest.mark.asyncio
async def test_inbound_handle_records_cmi_and_completes_server_role_handshake(tmp_path: Path):
    from types import SimpleNamespace

    from vaillant_gridx_bridge.eebus.frame import encode_connection_mode_init, encode_control_frame
    from vaillant_gridx_bridge.eebus.mdns import ShipPeer
    from vaillant_gridx_bridge.eebus.server import ShipHeatPumpServer

    bridge_identity = IdentityStore(tmp_path / "bridge-id-full-inbound").initialize()
    gridbox_ski = "e" * 40
    peer = ShipPeer(
        name="gridX-gridBox-test._ship._tcp.local.",
        host="192.0.2.20",
        port=47123,
        ski=gridbox_ski,
        ship_id="gridX-gridBox-test",
        brand="gridX",
        model="gridBox",
        device_type="EnergyManagementSystem",
        path="/ship/",
    )
    application = HeatPumpSpineApplication(
        local_device_address=bridge_identity.device_address,
        recorder=EventRecorder(tmp_path / "full-inbound-app-events.jsonl"),
    )
    recorder = EventRecorder(tmp_path / "full-inbound-events.jsonl")

    class FakeWebSocket:
        remote_address = ("192.0.2.20", 54321)
        request = SimpleNamespace(path="/ship/")
        subprotocol = "ship"

        def __init__(self):
            self.incoming = [
                encode_connection_mode_init(),
                encode_control_frame({"connectionHello": {"phase": "ready", "waiting": 60000}}),
                encode_control_frame({
                    "messageProtocolHandshake": {
                        "handshakeType": "announceMax",
                        "version": {"major": 1, "minor": 0},
                        "formats": {"format": ["JSON-UTF8"]},
                    }
                }),
                encode_control_frame({
                    "messageProtocolHandshake": {
                        "handshakeType": "select",
                        "version": {"major": 1, "minor": 0},
                        "formats": {"format": ["JSON-UTF8"]},
                    }
                }),
                encode_control_frame({"connectionPinState": {"pinState": "none"}}),
                encode_control_frame({"accessMethodsRequest": {}}),
                encode_control_frame({
                    "accessMethods": {"id": "gridX-gridBox-test", "dnsSd_mDns": {}}
                }),
            ]
            self.sent = []
            self.closed = []

        async def recv(self):
            if not self.incoming:
                raise RuntimeError("test stream complete")
            return self.incoming.pop(0)

        async def send(self, payload):
            self.sent.append(payload)

        async def close(self, code=1000, reason=""):
            self.closed.append((code, reason))

    server = ShipHeatPumpServer(
        identity=bridge_identity,
        application=application,
        peer_resolver=lambda host: peer if host == "192.0.2.20" else None,
        allowed_peer_ski=gridbox_ski,
        recorder=recorder,
    )
    await server._handle(FakeWebSocket())

    events = [json.loads(line) for line in (tmp_path / "full-inbound-events.jsonl").read_text().splitlines()]
    kinds = [event["kind"] for event in events]
    assert kinds[:4] == ["ship_connect", "gridbox_inbound_accepted", "ship_cmi_rx", "ship_cmi_tx"]
    assert "ship_connected" in kinds
    protocol_rx = [
        event["data"].get("handshake_type")
        for event in events
        if event["kind"] == "ship_control_rx"
        and event["data"].get("type") == "messageProtocolHandshake"
    ]
    assert protocol_rx == ["announceMax", "select"]


def test_node_management_destination_list_is_answered(tmp_path: Path):
    application = app(tmp_path)
    datagram = parse_spine_datagram(request({"nodeManagementDestinationListData": {}}))
    assert datagram is not None
    response = application.handle(datagram, MessageCounter())
    command = response["datagram"]["payload"]["cmd"][0]
    assert set(command) == {"nodeManagementDestinationListData"}
    data = command["nodeManagementDestinationListData"]["nodeManagementDestinationData"]
    assert data[0]["deviceDescription"]["deviceAddress"]["device"] == "d:_i:1_vgb-test"
    assert data[0]["deviceDescription"]["deviceType"] == "Generic"
    assert data[0]["deviceDescription"]["networkFeatureSet"] == "gateway"


def test_node_management_subscription_is_accepted_without_measurement_notify(tmp_path: Path):
    application = app(tmp_path)
    counter = MessageCounter()
    call = parse_spine_datagram(request({
        "nodeManagementSubscriptionRequestCall": {
            "subscriptionRequest": {
                "clientAddress": {"device": "d:gridbox", "entity": [0], "feature": 0},
                "serverAddress": {"device": "d:_i:1_vgb-test", "entity": [0], "feature": 0},
                "serverFeatureType": "NodeManagement",
            }
        }
    }, classifier="call"))
    assert call is not None
    result = application.handle(call, counter)
    assert result["datagram"]["payload"]["cmd"][0]["resultData"]["errorNumber"] == 0
    assert len(application.subscriptions) == 1
    assert application.subscriptions[0].server_feature_type == "NodeManagement"
    application.update_state(HeatPumpState(power_w=1234.0, observed_at=datetime.now(timezone.utc), source="test"))
    assert application.notifications(counter) == ()


def test_subscription_data_reports_accepted_subscriptions(tmp_path: Path):
    application = app(tmp_path)
    counter = MessageCounter()
    call = parse_spine_datagram(request({
        "nodeManagementSubscriptionRequestCall": {
            "subscriptionRequest": {
                "clientAddress": {"device": "d:gridbox", "entity": [0], "feature": 0},
                "serverAddress": {"entity": [0], "feature": 0},
                "serverFeatureType": "NodeManagement",
            }
        }
    }, classifier="call"))
    assert call is not None
    application.handle(call, counter)
    read = parse_spine_datagram(request({"nodeManagementSubscriptionData": {}}))
    assert read is not None
    response = application.handle(read, counter)
    entries = response["datagram"]["payload"]["cmd"][0]["nodeManagementSubscriptionData"]["subscriptionEntry"]
    assert len(entries) == 1
    assert entries[0]["serverAddress"]["device"] == "d:_i:1_vgb-test"


def test_subscription_feature_type_must_match_advertised_server_feature(tmp_path: Path):
    application = app(tmp_path)
    call = parse_spine_datagram(request({
        "nodeManagementSubscriptionRequestCall": {
            "subscriptionRequest": {
                "clientAddress": {"device": "d:gridbox", "entity": [0], "feature": 0},
                "serverAddress": {"device": "d:_i:1_vgb-test", "entity": [0], "feature": 0},
                "serverFeatureType": "Measurement",
            }
        }
    }, classifier="call"))
    assert call is not None
    result = application.handle(call, MessageCounter())
    assert result["datagram"]["payload"]["cmd"][0]["resultData"]["errorNumber"] != 0
    assert application.subscriptions == ()


def test_subscription_delete_removes_existing_subscription(tmp_path: Path):
    application = app(tmp_path)
    counter = MessageCounter()
    add = parse_spine_datagram(request({
        "nodeManagementSubscriptionRequestCall": {
            "subscriptionRequest": {
                "clientAddress": {"device": "d:gridbox", "entity": [0], "feature": 0},
                "serverAddress": {"device": "d:_i:1_vgb-test", "entity": [0], "feature": 0},
                "serverFeatureType": "NodeManagement",
            }
        }
    }, classifier="call"))
    assert add is not None
    application.handle(add, counter)
    delete = parse_spine_datagram(request({
        "nodeManagementSubscriptionDeleteCall": {
            "subscriptionDelete": {
                "clientAddress": {"device": "d:gridbox", "entity": [0], "feature": 0},
                "serverAddress": {"device": "d:_i:1_vgb-test", "entity": [0], "feature": 0},
            }
        }
    }, classifier="call"))
    assert delete is not None
    result = application.handle(delete, counter)
    assert result["datagram"]["payload"]["cmd"][0]["resultData"]["errorNumber"] == 0
    assert application.subscriptions == ()


def test_v019_hvac_room_state_matches_field_shape_and_dhw_keeps_overrun(tmp_path: Path):
    application = app(tmp_path)
    room = application.hvac_system_function_list((5, 1, 1))["hvacSystemFunctionData"][0]
    assert room == {
        "systemFunctionId": 0,
        "currentOperationModeId": 2,
        "isOperationModeChangeable": True,
    }
    assert "isOverrunActive" not in room

    dhw = application.hvac_system_function_list((4,))["hvacSystemFunctionData"][0]
    assert dhw["currentOperationModeId"] == 0
    assert dhw["isOperationModeChangeable"] is True
    assert dhw["isOverrunActive"] is False


def test_v019_hvac_subscription_emits_initial_state_notify_after_state_read(tmp_path: Path):
    application = app(tmp_path)
    counter = MessageCounter()
    before = application.notification_version
    call = parse_spine_datagram(request({
        "nodeManagementSubscriptionRequestCall": {
            "subscriptionRequest": {
                "clientAddress": {"device": "d:gridbox", "entity": [5], "feature": 1},
                "serverAddress": {"device": "d:_i:1_vgb-test", "entity": [5, 1, 1], "feature": 9},
                "serverFeatureType": "HVAC",
            }
        }
    }, classifier="call"))
    assert call is not None
    result = application.handle(call, counter)
    assert result["datagram"]["payload"]["cmd"][0]["resultData"]["errorNumber"] == 0
    # The notification is deliberately held until GridX completes its initial HVAC state read.
    assert application.notification_version == before
    assert application.notifications(counter) == ()

    state_read = parse_spine_datagram(request(
        {"hvacSystemFunctionListData": {}},
        destination={"entity": [5, 1, 1], "feature": 9},
    ))
    assert state_read is not None
    reply = application.handle(state_read, counter)
    assert reply["datagram"]["payload"]["cmd"][0]["hvacSystemFunctionListData"]
    assert application.notification_version == before + 1

    notifications = application.notifications(counter)
    assert len(notifications) == 1
    datagram = notifications[0]["datagram"]
    assert datagram["header"]["cmdClassifier"] == "notify"
    assert datagram["header"]["addressSource"] == {
        "device": "d:_i:1_vgb-test",
        "entity": [5, 1, 1],
        "feature": 9,
    }
    assert datagram["header"]["addressDestination"] == {
        "device": "d:gridbox",
        "entity": [5],
        "feature": 1,
    }
    command = datagram["payload"]["cmd"][0]
    assert set(command) == {"hvacSystemFunctionListData"}
    item = command["hvacSystemFunctionListData"]["hvacSystemFunctionData"][0]
    assert item["currentOperationModeId"] == 2
    assert item["isOperationModeChangeable"] is True
    assert "isOverrunActive" not in item

    # Initial HVAC state is sent exactly once. Later static power polls must not spam HVAC state.
    assert application.notifications(counter) == ()
    log = (tmp_path / "events.jsonl").read_text()
    assert '"kind":"hvac_initial_state_notification_queued"' in log
    assert '"kind":"hvac_initial_state_notification_prepared"' in log


def test_v020_parent_heatpump_mpc_mirror_is_advertised_without_removing_compressor_path(tmp_path: Path):
    application = app(tmp_path)
    discovery = application.detailed_discovery()
    features = {
        (
            tuple(item["description"]["featureAddress"]["entity"]),
            item["description"]["featureAddress"]["feature"],
        ): item["description"]["featureType"]
        for item in discovery["featureInformation"]
    }
    assert {
        feature_id: feature_type
        for ((entity, feature_id), feature_type) in features.items()
        if entity == (3,)
    } == {4: "DeviceClassification", 7: "ElectricalConnection", 11: "Measurement"}
    assert {
        feature_id: feature_type
        for ((entity, feature_id), feature_type) in features.items()
        if entity == (3, 1)
    } == {7: "ElectricalConnection", 11: "Measurement", 19: "SmartEnergyManagementPs"}

    application.update_state(
        HeatPumpState(power_w=1234.0, observed_at=datetime.now(timezone.utc), source="test")
    )
    parent_desc = application.measurement_description((3,))["measurementDescriptionData"]
    child_desc = application.measurement_description((3, 1))["measurementDescriptionData"]
    assert parent_desc == child_desc
    assert parent_desc[0]["measurementId"] == 9
    assert parent_desc[0]["scopeType"] == "acPowerTotal"
    assert application.measurement_list((3,))["measurementData"][0]["value"] == {
        "number": 12340,
        "scale": -1,
    }


def test_v020_parent_measurement_subscription_can_deliver_static_1234w(tmp_path: Path):
    application = app(tmp_path)
    application.update_state(
        HeatPumpState(power_w=1234.0, observed_at=datetime.now(timezone.utc), source="test")
    )
    counter = MessageCounter()
    call = parse_spine_datagram(request({
        "nodeManagementSubscriptionRequestCall": {
            "subscriptionRequest": {
                "clientAddress": {"device": "d:gridbox", "entity": [5], "feature": 2},
                "serverAddress": {"device": "d:_i:1_vgb-test", "entity": [3], "feature": 11},
                "serverFeatureType": "Measurement",
            }
        }
    }, classifier="call"))
    assert call is not None
    result = application.handle(call, counter)
    assert result["datagram"]["payload"]["cmd"][0]["resultData"]["errorNumber"] == 0

    notifications = application.notifications(counter)
    assert len(notifications) == 1
    datagram = notifications[0]["datagram"]
    assert datagram["header"]["addressSource"] == {
        "device": "d:_i:1_vgb-test",
        "entity": [3],
        "feature": 11,
    }
    measurement = datagram["payload"]["cmd"][0]["measurementListData"]["measurementData"][0]
    assert measurement["measurementId"] == 9
    assert measurement["value"] == {"number": 12340, "scale": -1}
    log = (tmp_path / "events.jsonl").read_text()
    assert '"kind":"measurement_subscription"' in log


def test_v020_parent_mpc_probe_records_profile_and_parent_read(tmp_path: Path):
    application = app(tmp_path)
    application.update_state(
        HeatPumpState(power_w=1234.0, observed_at=datetime.now(timezone.utc), source="test")
    )
    counter = MessageCounter()

    use_case_read = parse_spine_datagram(request({"nodeManagementUseCaseData": {}}))
    assert use_case_read is not None
    application.handle(use_case_read, counter)

    parent_measurement_read = parse_spine_datagram(request(
        {"measurementListData": {}},
        destination={"entity": [3], "feature": 11},
    ))
    assert parent_measurement_read is not None
    reply = application.handle(parent_measurement_read, counter)
    value = reply["datagram"]["payload"]["cmd"][0]["measurementListData"]["measurementData"][0]["value"]
    assert value == {"number": 12340, "scale": -1}

    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    profile = next(event for event in events if event["kind"] == "parent_mpc_mirror_profile")
    assert profile["data"]["parent"]["entity"] == [3]
    assert profile["data"]["parent"]["measurement_feature"] == 11
    assert profile["data"]["parent"]["power_w"] == 1234.0
    probe_read = next(event for event in events if event["kind"] == "parent_mpc_mirror_request")
    assert probe_read["data"]["entity"] == [3]
    assert probe_read["data"]["commands"] == ["measurementListData"]


def test_v021_power_measurement_uses_complete_spine_value_semantics_on_parent_and_child(tmp_path: Path):
    application = app(tmp_path)
    observed = datetime(2026, 8, 19, 1, 27, 29, 367000, tzinfo=timezone.utc)
    application.update_state(HeatPumpState(power_w=1234.0, observed_at=observed, source="test"))

    expected = {
        "measurementId": 9,
        "valueType": "value",
        "timestamp": "2026-08-19T01:27:29.367Z",
        "value": {"number": 12340, "scale": -1},
        "valueSource": "measuredValue",
        "valueState": "normal",
    }
    assert application.measurement_list((3,))["measurementData"] == [expected]
    assert application.measurement_list((3, 1))["measurementData"] == [expected]


def test_v021_measurement_read_records_exact_semantic_payload(tmp_path: Path):
    application = app(tmp_path)
    observed = datetime(2026, 8, 19, 1, 27, 29, 367000, tzinfo=timezone.utc)
    application.update_state(HeatPumpState(power_w=1234.0, observed_at=observed, source="test"))
    counter = MessageCounter()
    read = parse_spine_datagram(request(
        {"measurementListData": {}},
        destination={"entity": [3], "feature": 11},
    ))
    assert read is not None
    response = application.handle(read, counter)
    measurement = response["datagram"]["payload"]["cmd"][0]["measurementListData"]["measurementData"][0]
    assert measurement["valueType"] == "value"
    assert measurement["timestamp"] == "2026-08-19T01:27:29.367Z"
    assert measurement["valueSource"] == "measuredValue"
    assert measurement["valueState"] == "normal"

    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    event = next(event for event in events if event["kind"] == "measurement_value_semantics")
    assert event["data"]["delivery"] == "read_reply"
    assert event["data"]["entity"] == [3]
    assert event["data"]["measurement"] == measurement


def test_v021_measurement_notify_records_exact_semantic_payload(tmp_path: Path):
    application = app(tmp_path)
    observed = datetime(2026, 8, 19, 1, 27, 30, 421000, tzinfo=timezone.utc)
    application.update_state(HeatPumpState(power_w=1234.0, observed_at=observed, source="test"))
    counter = MessageCounter()
    call = parse_spine_datagram(request({
        "nodeManagementSubscriptionRequestCall": {
            "subscriptionRequest": {
                "clientAddress": {"device": "d:gridbox", "entity": [5], "feature": 1},
                "serverAddress": {"device": "d:_i:1_vgb-test", "entity": [3], "feature": 11},
                "serverFeatureType": "Measurement",
            }
        }
    }, classifier="call"))
    assert call is not None
    application.handle(call, counter)

    notifications = application.notifications(counter)
    assert len(notifications) == 1
    measurement = notifications[0]["datagram"]["payload"]["cmd"][0]["measurementListData"]["measurementData"][0]
    assert measurement == {
        "measurementId": 9,
        "valueType": "value",
        "timestamp": "2026-08-19T01:27:30.421Z",
        "value": {"number": 12340, "scale": -1},
        "valueSource": "measuredValue",
        "valueState": "normal",
    }

    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    event = next(
        event
        for event in events
        if event["kind"] == "measurement_value_semantics" and event["data"]["delivery"] == "notify"
    )
    assert event["data"]["entity"] == [3]
    assert event["data"]["measurement"] == measurement
