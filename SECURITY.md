# Security policy

Do not publish:

- SHIP private keys
- device certificates from real installations
- bearer/API tokens
- customer serial numbers
- private network captures containing credentials
- unredacted event journals from real installations

For security reports, open a minimal GitHub issue without secrets and request a private contact channel.

The bridge is designed to be telemetry-only. Application writes are rejected rather than forwarded to the physical heat pump.
