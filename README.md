# Vaillant gridX Bridge

An independent, telemetry-only EEBUS/SHIP/SPINE proxy that presents heat-pump power to a local gridX gridBox using a Vaillant VR921-compatible device profile.

> **Status:** field-proven interoperability prototype. It is not a Vaillant, gridX, E.ON, or Viessmann product and is not endorsed by any of those companies.

## Why this proxy exists

In one residential field installation, the physical Vaillant VR921 exposed useful heat-pump electrical power through EEBUS/SPINE, but the gridX portal showed no useful live heat-pump power for the native integration.

The observed VR921 topology placed `acPowerTotal` on the compressor child entity:

```text
HeatPumpAppliance  entity 3
└── Compressor     entity 3.1
    ├── ElectricalConnection feature 7
    └── Measurement          feature 11
        └── measurementId 9 / acPowerTotal
```

The proxy was built to answer a narrow interoperability question:

> If the same real power value is presented in a topology that is easier for the gridX asset mapper to resolve, will the gridBox ingest and display it?

The answer in the field test was **yes**.

## What the proxy changes

The proxy keeps the field-observed compressor measurement and adds a compatibility mirror on the parent heat-pump entity:

```text
Physical VR921 shape used for power:
  3.1 / feature 11 / measurementId 9 -> acPowerTotal

Proxy:
  3.1 / feature 11 / measurementId 9 -> acPowerTotal
  3   / feature 11 / measurementId 9 -> same acPowerTotal  (compatibility mirror)
```

Both paths carry the **same sample**, timestamp and SPINE value semantics. The proxy is not inventing a second physical load and must not be interpreted as two heat pumps.

The field-proven `MeasurementData` shape is:

```json
{
  "measurementId": 9,
  "valueType": "value",
  "timestamp": "<source observation timestamp>",
  "value": {"number": 90, "scale": -1},
  "valueSource": "measuredValue",
  "valueState": "normal"
}
```

`90 × 10^-1 = 9.0 W`.

## End-to-end architecture

```text
Physical heat pump / VR921
          │
          │ independent telemetry
          ▼
  normalized data source
  (HEMS, JSON file, future direct reader)
          │
          ▼
  Vaillant gridX Bridge
  ├─ own P-256/X.509 SHIP identity
  ├─ mDNS _ship._tcp advertisement
  ├─ inbound SHIP server
  ├─ VR921-like SPINE topology
  ├─ compressor power measurement
  └─ parent compatibility mirror
          │
          ▼
       gridBox
          │
          ▼
     gridX portal
```

The proxy uses **its own cryptographic identity**. It never copies the physical VR921 private key, certificate or SKI.

## Why the manufacturer-side integration can be improved without a proxy

This proxy should not be necessary if the consumer of the native EEBUS topology resolves power semantically instead of requiring a particular entity placement.

Based on the field observation, the most useful improvement in the gridX integration would be:

1. Traverse child entities of `HeatPumpAppliance` when resolving electrical measurements.
2. Recognize `Measurement` + `ElectricalConnection` semantics and `scopeType=acPowerTotal`, even when the measurement is located on `Compressor` rather than directly on the parent heat-pump entity.
3. Prefer a valid, fresh child measurement over an empty live value.
4. If an exact appliance-level aggregate is unavailable, expose the best available measurement as an **estimated/fallback value** with provenance and quality metadata instead of displaying no live power.
5. Avoid silently treating “measurement not mapped” as `0 W`; unknown and zero are different states.

The principle is simple:

> **A clearly marked approximate/fallback measurement is more useful than no measurement at all.**

For a heat pump, compressor electrical power is usually a meaningful lower-level signal. If auxiliary loads are not included, the UI can label it accordingly rather than discarding the value.

See [docs/GRIDX_INTEROP_FINDINGS.md](docs/GRIDX_INTEROP_FINDINGS.md) for the detailed field findings and suggested consumer behavior.

## Safety model

This project is deliberately **telemetry-only**.

- gridX is not granted authority over the physical heat pump.
- Application writes are recorded and rejected fail-closed.
- The proxy does not forward gridX control commands to the real Vaillant system.
- The gridBox is allow-listed by its discovered SHIP SKI.
- Pairing is normally `inbound_only`: the gridBox initiates SHIP.
- Runtime identity is persistent and must be backed up after commissioning.

## Supported telemetry sources

### HEMS client source

The bridge can consume an independent HTTPS client API:

```toml
[source]
kind = "hems-client"
hems_url = "https://127.0.0.1:8765"
hems_token_env = "HEMS_API_TOKEN"
poll_interval_s = 2.0
```

Keep the bearer token outside the TOML file:

```bash
export HEMS_API_TOKEN='...'
```

### Normalized JSON source

A completely independent producer can write:

```json
{
  "power_w": 1876,
  "observed_at": "2026-08-19T12:00:00+00:00",
  "compressor_running": true,
  "dhw_temperature_c": 48.2,
  "dhw_target_c": 50.0,
  "operating_mode": "heating"
}
```

### Static qualification source

Before connecting live telemetry, a conspicuous fixed value such as `1234 W` is useful to prove only the southbound gridX mapping path.

## Installation

Python 3.11+:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -U pip
pip install -e .
cp config.example.toml config.toml
```

Discover the gridBox:

```bash
vaillant-gridx-bridge discover --seconds 10
```

Copy only the gridBox's advertised SKI into `network.gridbox_ski`.

Create an independent bridge identity:

```bash
vaillant-gridx-bridge identity --state-dir ./state
```

After successful commissioning, freeze that identity in configuration and back up the state directory.

## Docker

The Docker deployment uses host networking because EEBUS discovery relies on LAN-local mDNS and SHIP:

```bash
cp .env.example .env
mkdir -p runtime/state runtime/input
cp config.example.toml runtime/config.toml

docker compose build
docker compose run --rm --no-deps bridge discover --seconds 10
docker compose run --rm --no-deps bridge identity --state-dir /state
docker compose up -d
```

## Pairing sequence

A successful gridBox pairing typically looks like:

```text
mDNS discovery
  -> inbound TCP/TLS/SHIP connection from gridBox
  -> CMI
  -> connectionHello
  -> pairing pending (remote trust pending)
  -> user approves/couples the discovered device
  -> ship_connected
  -> SPINE discovery/subscription
  -> measurementListData notifications
```

A SHIP close with application code `4452` and text similar to `Node rejected by application` means the network path works but the remote application has not accepted that identity.

Do not rotate identities repeatedly during troubleshooting. A new SKI can create another logical asset. Treat certificate, SKI, SHIP-ID, scanner ID and mDNS identity as one commissioning unit.

## Field result

The final field test proved the full chain:

```text
real normalized heat-pump power
  -> proxy source_state
  -> SPINE measurementId 9
  -> gridBox subscription/notify
  -> gridX portal live power
```

At a 9 W standby sample, the portal displayed approximately `0.01 kW`. During compressor operation the proxy also followed multi-kilowatt live values from the upstream source.

## Known limitations

- This is a field-derived interoperability implementation, not an official EEBUS conformance product.
- Only electrical power is fully field-qualified end-to-end in this release.
- Source failures in 0.1.21 are logged; a future release should additionally age out stale last-good telemetry explicitly.
- The parent power feature is a compatibility mirror and may be unnecessary if a future gridX release resolves child compressor measurements natively.
- Device behavior can differ by gridBox/gridX software version, Vaillant firmware and topology.

## Licensing

This repository is source-available for noncommercial use under the **PolyForm Noncommercial License 1.0.0**. Commercial use requires a separate written commercial license from the copyright holder. See [LICENSE](LICENSE) and [COMMERCIAL-LICENSING.md](COMMERCIAL-LICENSING.md).

Why not GPL? The GNU GPL explicitly allows commercial use and selling copies. Adding a “private users only” restriction would contradict the GPL. This project therefore uses a noncommercial source-available license to match the intended licensing model.

## Trademark and affiliation notice

Vaillant, VR921, aroTHERM, gridX, gridBox, E.ON, Viessmann and other marks belong to their respective owners. Names are used only to describe interoperability. This project is independent and unofficial.
