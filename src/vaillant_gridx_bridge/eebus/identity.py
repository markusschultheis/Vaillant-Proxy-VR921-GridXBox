from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class IdentityPaths:
    certificate: Path
    private_key: Path


@dataclass(frozen=True, slots=True)
class Identity:
    ski: str
    paths: IdentityPaths
    ship_id: str

    @property
    def device_address(self) -> str:
        return f"d:_i:1_{self.ship_id}"


class IdentityStore:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)

    @property
    def paths(self) -> IdentityPaths:
        return IdentityPaths(self.state_dir / "ship-cert.pem", self.state_dir / "ship-key.pem")

    def exists(self) -> bool:
        paths = self.paths
        return paths.certificate.exists() and paths.private_key.exists()

    def load_existing(self) -> Identity:
        paths = self.paths
        if not paths.certificate.exists() and not paths.private_key.exists():
            raise RuntimeError(
                "frozen SHIP identity is missing; restore runtime/state/identity before starting"
            )
        if paths.certificate.exists() != paths.private_key.exists():
            raise RuntimeError("incomplete SHIP identity; refusing to regenerate the frozen identity")
        return self.load()

    def initialize(self, *, common_name: str = "Vaillant GridX Bridge") -> Identity:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass
        paths = self.paths
        if paths.certificate.exists() and paths.private_key.exists():
            return self.load()
        if paths.certificate.exists() != paths.private_key.exists():
            raise RuntimeError("incomplete SHIP identity; refusing to replace only one file")
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        now = dt.datetime.now(dt.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256())
        )
        paths.private_key.write_bytes(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ))
        paths.certificate.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        try:
            os.chmod(paths.private_key, 0o600)
        except OSError:
            pass
        return self.load()

    def load(self) -> Identity:
        from cryptography import x509
        from cryptography.x509.oid import ExtensionOID
        paths = self.paths
        cert = x509.load_pem_x509_certificate(paths.certificate.read_bytes())
        try:
            ski = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_KEY_IDENTIFIER).value.digest.hex()
        except x509.ExtensionNotFound:
            ski = x509.SubjectKeyIdentifier.from_public_key(cert.public_key()).digest.hex()
        ski = ski.lower()
        return Identity(ski=ski, paths=paths, ship_id=f"vgb-{ski[:12]}")
