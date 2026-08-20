# gridX / Vaillant EEBUS interoperability findings

## Scope

This document records one field-tested interoperability case between a Vaillant VR921-style EEBUS topology and a gridX gridBox. It is an engineering observation, not a claim about every gridX deployment or every Vaillant firmware version.

## Observed native topology

The physical gateway exposed a heat-pump appliance with a compressor child. The relevant electrical path was observed on the compressor:

```text
Entity 3      HeatPumpAppliance
Entity 3.1    Compressor
  Feature 7   ElectricalConnection
  Feature 11  Measurement
  Feature 19  SmartEnergyManagementPs
```

The useful electrical measurement was:

```text
measurementId: 9
scopeType: acPowerTotal
unit: W
```

The parent heat-pump entity did not expose the same Measurement feature in the observed physical topology.

## Native integration symptom

The gridX portal created/recognized a heat-pump asset, but the live electrical power was absent or unusable even while a real compressor power measurement was available deeper in the SPINE topology.

That mismatch motivated a compatibility experiment rather than an attempt to control the heat pump.

## Proxy experiment

The proxy reproduced the relevant VR921 topology and kept the compressor measurement at `3.1/11`. It additionally exposed the same power sample at `3/11`:

```text
3.1/11 -> physical-style compressor Measurement
3/11   -> compatibility mirror on HeatPumpAppliance
```

The two paths share the same:

- `measurementId=9`
- `scopeType=acPowerTotal`
- source observation timestamp
- numeric power value
- `valueSource=measuredValue`
- `valueState=normal`

After the gridBox subscribed to the proxy, the portal displayed the live value. This strongly suggests that parent-local availability of the power measurement is important to the current consumer-side mapping in this field configuration.

## What the proxy does differently from the physical device

| Area | Physical VR921 observation | Proxy |
|---|---|---|
| Identity | OEM device identity | independent generated P-256/X.509 identity |
| Manufacturer/model labels | Vaillant / VR921 | compatibility labels Vaillant / VR921 |
| SHIP | physical gateway | independent inbound SHIP server |
| Power source | device-local telemetry | normalized external source |
| Compressor power | entity `3.1`, feature `11` | same |
| Parent power | not observed on entity `3` | same value mirrored on `3/11` |
| Control | native device capabilities | telemetry-only, writes blocked |
| Timestamp | device observation | upstream normalized observation |

## Recommended gridX consumer behavior

The clean fix belongs on the consumer side, so the native physical device does not need a proxy.

### 1. Resolve measurements semantically, not only by fixed entity path

When a `HeatPumpAppliance` has child entities, traverse them for electrical measurements. A `Compressor` child with `Measurement` and `ElectricalConnection` is a natural candidate.

### 2. Use `scopeType=acPowerTotal`

Prefer semantic descriptors such as measurement scope, unit and electrical-connection metadata over an assumption that total power must be attached directly to the parent heat-pump entity.

### 3. Distinguish zero from unknown

No mapped measurement must not become `0 W`. `0 W` is a real measurement; “not found/not mapped” is unknown.

### 4. Add a fallback hierarchy

A practical hierarchy could be:

```text
1. fresh appliance-level acPowerTotal
2. fresh compressor-level acPowerTotal
3. aggregate of compatible electrical child measurements
4. estimated/fallback value with explicit quality/provenance
5. unknown
```

This is preferable to showing no live value when a useful subordinate measurement exists.

### 5. Mark approximations honestly

Compressor power may omit pumps, heaters or auxiliaries depending on the appliance model. If it is used as a fallback, expose that provenance in the data model/UI, for example:

```text
value: 2.18 kW
quality: estimated/fallback
source: compressor acPowerTotal
```

The user gets useful information without pretending it is a perfect appliance aggregate.

### 6. Keep mapping independent from commissioning identity

SHIP trust/commissioning and SPINE measurement mapping are separate concerns. A successfully paired asset should not need an artificial parent measurement if a semantically valid child measurement exists.

## Why “approximate is better than missing” can be correct here

Energy-management systems often need a current load estimate for visualization, forecasting and optimization. A known-quality lower-level measurement can be more valuable than an empty signal, provided:

- it is fresh,
- its provenance is explicit,
- unknown is not confused with zero,
- quality is carried through,
- the value is not used outside its declared semantics.

This is especially relevant for heat pumps, where compressor power is often the dominant electrical load during operation.

## Evidence from the proxy path

The field-proven sequence was:

```text
source_state power_w = 9.0
  -> MeasurementData number=90 scale=-1
  -> notify from entity 3 / feature 11
  -> notify from entity 3.1 / feature 11
  -> gridBox subscription destination
  -> portal approximately 0.01 kW
```

The same source path previously followed multi-kilowatt compressor operation. The compatibility mirror did not change the measured power; it changed only where the same semantic value was exposed in the SPINE topology.

## Non-goals

This work does not attempt to:

- bypass SHIP trust,
- clone the physical VR921 identity,
- take control authority from the OEM controller,
- falsify energy values,
- claim formal EEBUS certification.
