# Pairing and identity notes

## Identity is persistent state

The bridge generates its own P-256 keypair and X.509 certificate. The certificate-derived SKI and bridge SHIP-ID must stay stable after commissioning.

Never copy a physical VR921 private key, certificate or SKI.

Treat these values as one logical commissioning identity:

```text
private key
certificate
SKI
SHIP-ID
scanner-facing device ID
mDNS service/host name
```

Back up the state directory after successful pairing.

## Discovery

The bridge advertises `_ship._tcp.local.` with a VR921-compatible scanner profile, for example:

```text
service: vr921_<synthetic-id>._ship._tcp.local.
host:    vr921-<synthetic-id>.local.
port:    12480
path:    /ship/
brand:   Vaillant
model:   VR921
type:    Gateway
register:false
```

The scanner-facing ID is not a replacement for the cryptographic SHIP identity.

## Direction

The recommended qualification mode is:

```toml
[pairing]
connect_mode = "inbound_only"
```

The gridBox discovers the proxy and initiates SHIP.

## Trust states

A normal new-node sequence can include:

```text
local_trust=ready
remote_trust=pending
```

The remote application must then accept/couple the new identity. A `4452 Node rejected by application` close indicates that the network/TLS/SHIP path reached the remote application but the node was not accepted.

## Do not rotate identity as a first troubleshooting step

Repeated identity generation can create multiple logical assets. First separate the problem by layer:

```text
1. mDNS discovery
2. TCP listener
3. TLS / SKI
4. SHIP CMI + hello
5. application trust / pairing
6. SPINE discovery
7. subscriptions
8. measurement notifications
9. portal mapping
```
