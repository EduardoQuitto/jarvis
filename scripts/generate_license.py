#!/usr/bin/env python3
"""Administrative license keypair generator and JWT issuer for J.A.R.V.I.S.

AUTHOR / VENDOR USE ONLY — NEVER distribute the generated private key to clients
or commit private keys to version control.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Literal, Optional, Tuple

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key as generate_rsa_key


def generate_keypair(
    algorithm: Literal["EdDSA", "RS256"] = "EdDSA",
) -> Tuple[str, str]:
    """Generate an asymmetric PEM keypair ``(private_pem, public_pem)``."""
    if algorithm == "EdDSA":
        private_key = Ed25519PrivateKey.generate()
    elif algorithm == "RS256":
        private_key = generate_rsa_key(public_exponent=65537, key_size=2048)
    else:
        raise ValueError(f"Unsupported algorithm: {algorithm!r}. Use 'EdDSA' or 'RS256'.")

    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")

    return private_pem, public_pem


def issue_license(
    *,
    private_key_pem: str,
    customer_id: str,
    installation_id: str,
    max_devices: int = 5,
    tier: Literal["standard", "enterprise"] = "standard",
    valid_days: int = 365,
    algorithm: Literal["EdDSA", "RS256"] = "EdDSA",
    issued_at: Optional[float] = None,
) -> str:
    """Sign and return a commercial J.A.R.V.I.S. license JWT."""
    if not customer_id or not customer_id.strip():
        raise ValueError("customer_id must not be empty")
    if not installation_id or not installation_id.strip():
        raise ValueError("installation_id must not be empty")
    if max_devices < 1:
        raise ValueError("max_devices must be >= 1")
    if tier not in ("standard", "enterprise"):
        raise ValueError(f"Invalid tier: {tier!r}. Must be 'standard' or 'enterprise'.")
    if valid_days < 1:
        raise ValueError("valid_days must be >= 1")
    if algorithm not in ("EdDSA", "RS256"):
        raise ValueError(f"Unsupported algorithm: {algorithm!r}")

    iat = float(issued_at if issued_at is not None else time.time())
    exp = iat + (valid_days * 86400.0)

    payload = {
        "customer_id": customer_id.strip(),
        "installation_id": installation_id.strip(),
        "max_devices": int(max_devices),
        "tier": tier,
        "issued_at": int(iat),
        "expires_at": int(exp),
    }
    return jwt.encode(payload, private_key_pem, algorithm=algorithm)


def _write_private_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="J.A.R.V.I.S. Commercial License Generator (Vendor Only)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    keygen_p = subparsers.add_parser("keygen", help="Generate asymmetric signing keypair")
    keygen_p.add_argument("--alg", choices=["EdDSA", "RS256"], default="EdDSA")
    keygen_p.add_argument("--private-out", default="license_private.pem")
    keygen_p.add_argument("--public-out", default="license_public.pem")

    issue_p = subparsers.add_parser("issue", help="Issue a signed customer license JWT")
    issue_p.add_argument("--private-key", required=True, help="Path to private PEM key")
    issue_p.add_argument("--customer-id", required=True)
    issue_p.add_argument("--installation-id", required=True)
    issue_p.add_argument("--max-devices", type=int, default=5)
    issue_p.add_argument("--tier", choices=["standard", "enterprise"], default="standard")
    issue_p.add_argument("--days", type=int, default=365)
    issue_p.add_argument("--alg", choices=["EdDSA", "RS256"], default="EdDSA")
    issue_p.add_argument("--out", default="", help="Optional output file path (e.g. license.key)")

    args = parser.parse_args(argv)

    if args.command == "keygen":
        priv_pem, pub_pem = generate_keypair(algorithm=args.alg)
        priv_path = Path(args.private_out)
        pub_path = Path(args.public_out)
        _write_private_file(priv_path, priv_pem)
        pub_path.parent.mkdir(parents=True, exist_ok=True)
        pub_path.write_text(pub_pem, encoding="utf-8")
        print(f"Private key saved to: {priv_path} (KEEP SECRET, NEVER COMMIT OR DISTRIBUTE)")
        print(f"Public key saved to:  {pub_path} (Embed in security/license_manager.py)")
        print("\nPublic Key PEM:\n" + pub_pem)
        return 0

    if args.command == "issue":
        priv_pem = Path(args.private_key).read_text(encoding="utf-8")
        token = issue_license(
            private_key_pem=priv_pem,
            customer_id=args.customer_id,
            installation_id=args.installation_id,
            max_devices=args.max_devices,
            tier=args.tier,
            valid_days=args.days,
            algorithm=args.alg,
        )
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(token + "\n", encoding="utf-8")
            print(f"License key written to: {out_path}")
        else:
            print(token)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
