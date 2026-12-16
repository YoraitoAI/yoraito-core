"""Sealed handoff of tokens from the hosted exchange to the local daemon.

The hosted exchange swaps the authorization code for tokens, then has to get
them to the daemon on the user's machine. It does that by redirecting the
browser to ``http://127.0.0.1:<port>/...``. A URL ends up in browser history,
so the tokens travel encrypted to a key only that daemon holds:

* the daemon makes a fresh P-256 key pair for each login and puts the public
  key in ``state``;
* the exchange makes its own ephemeral key, derives a shared key with ECDH and
  HKDF-SHA256, and encrypts with AES-256-GCM, binding the nonce as associated
  data;
* the daemon decrypts with the private key, which never leaves its memory, and
  only for a nonce it issued and has not used.

P-256, HKDF and AES-GCM are in WebCrypto, so the exchange can also run as a
JavaScript edge worker with the same format.
"""

from __future__ import annotations

import base64
import json
import os

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

INFO = b"yoraito-token-handoff-v1"


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_keypair() -> tuple[ec.EllipticCurvePrivateKey, str]:
    # P-256 (128-bit security) is the curve the "s1" handoff format is defined with: the relay and every desktop client derive
    # the same key, and they can run different core versions. A stronger curve is a new format version ("s2"), not a swap here.
    private = ec.generate_private_key(ec.SECP256R1())  # nosemgrep: python.cryptography.security.insufficient-ec-key-size.insufficient-ec-key-size
    public = private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return private, _b64e(public)


def _derive(private: ec.EllipticCurvePrivateKey, peer_public: bytes) -> bytes:
    peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer_public)
    shared = private.exchange(ec.ECDH(), peer)
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=INFO).derive(shared)


def seal(payload: dict, recipient_public_b64: str, aad: str) -> str:
    ephemeral = ec.generate_private_key(ec.SECP256R1())  # nosemgrep: python.cryptography.security.insufficient-ec-key-size.insufficient-ec-key-size  (the "s1" format, see new_keypair)
    key = _derive(ephemeral, _b64d(recipient_public_b64))
    nonce = os.urandom(12)
    ciphertext = AESGCM(key).encrypt(nonce, json.dumps(payload).encode(), aad.encode())
    epk = ephemeral.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return ".".join(["s1", _b64e(epk), _b64e(nonce), _b64e(ciphertext)])


def open_sealed(blob: str, private: ec.EllipticCurvePrivateKey, aad: str) -> dict:
    parts = (blob or "").split(".")
    if len(parts) != 4 or parts[0] != "s1":
        raise ValueError("malformed sealed payload")
    key = _derive(private, _b64d(parts[1]))
    plaintext = AESGCM(key).decrypt(_b64d(parts[2]), _b64d(parts[3]), aad.encode())
    return json.loads(plaintext)
