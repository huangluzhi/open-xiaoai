"""Make a private, one-speaker TLS pairing. The signing key is never saved."""

import argparse
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address
import json
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


PAIR = Path(__file__).resolve().parent / ".local" / "pair"


def local_address(value):
    address = IPv4Address(value)
    if not address.is_private or address.is_unspecified or address.is_link_local:
        raise ValueError("A private IPv4 address is required")
    return address


def create_pair(folder, computer, speaker):
    host = local_address(computer)
    peer = local_address(speaker)
    if peer.is_loopback != host.is_loopback or (host == peer and not host.is_loopback):
        raise ValueError("Check the computer and speaker addresses")
    folder.mkdir(parents=True, exist_ok=False)
    now = datetime.now(timezone.utc)

    def new_key():
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def certificate(label, key, issuer):
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, label)])
        is_root = issuer is None
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject if is_root else issuer.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1825))
            .add_extension(x509.BasicConstraints(ca=is_root, path_length=0 if is_root else None),
                           critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()),
                           critical=False)
            .add_extension(x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=not is_root,
                data_encipherment=False, key_agreement=False, key_cert_sign=is_root,
                crl_sign=is_root, encipher_only=False, decipher_only=False), critical=True)
        )
        if not is_root:
            purpose = (ExtendedKeyUsageOID.SERVER_AUTH if label == "computer"
                       else ExtendedKeyUsageOID.CLIENT_AUTH)
            builder = builder.add_extension(x509.ExtendedKeyUsage([purpose]), critical=False)
            address = host if label == "computer" else peer
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]),
                                            critical=False)
        return builder.sign(signing_key, hashes.SHA256())

    signing_key = new_key()
    root = certificate("LX06 single device pairing", signing_key, None)
    (folder / "ca.pem").write_bytes(root.public_bytes(serialization.Encoding.PEM))
    for label in ("computer", "speaker"):
        key = new_key()
        cert = certificate(label, key, root)
        (folder / f"{label}.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (folder / f"{label}.key").write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption()))
    settings = {"computer": str(host), "speaker": str(peer)}
    (folder / "addresses.json").write_text(json.dumps(settings, indent=2), encoding="ascii")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("computer")
    parser.add_argument("speaker")
    args = parser.parse_args()
    create_pair(PAIR, args.computer, args.speaker)
    print("Pairing created locally. No system certificate store was changed.")
