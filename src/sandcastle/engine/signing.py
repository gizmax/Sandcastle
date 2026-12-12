"""Pluggable signing backends for the black-box audit trail.

The default backend is HMAC-SHA256 keyed by the ``audit_key`` setting
(``SANDCASTLE_AUDIT_KEY`` / ``AUDIT_KEY`` env var) - stdlib only, no extra
dependencies. The ``AuditSigner`` interface is deliberately minimal so an
asymmetric backend (e.g. Ed25519 via the optional ``cryptography`` extra)
can be registered later without touching any caller: signatures embed the
``alg`` identifier, and verification dispatches on it.

Audit checkpoints (design 049) use ``Ed25519Signer``, keyed from the
environment or a file via ``get_checkpoint_signer`` - never the database. It
needs the optional ``cryptography`` package and degrades to "unsigned" without
it; this module imports nothing from ``cryptography`` at import time.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from abc import ABC, abstractmethod

logger = logging.getLogger(__name__)


class AuditSigner(ABC):
    """A signing backend: produces and verifies detached signatures.

    Implementations must set ``alg`` to a stable identifier that is stored
    alongside every signature, so files remain verifiable after new
    backends are added.
    """

    alg: str

    @abstractmethod
    def sign(self, message: bytes) -> str:
        """Return a hex-encoded detached signature over *message*."""

    @abstractmethod
    def verify(self, message: bytes, signature: str) -> bool:
        """True if *signature* is a valid signature over *message*."""


class HmacSigner(AuditSigner):
    """HMAC-SHA256 signer keyed by a shared secret (stdlib only)."""

    alg = "hmac-sha256"

    def __init__(self, key: str) -> None:
        if not key:
            raise ValueError("HmacSigner requires a non-empty key")
        self._key = key.encode("utf-8")

    def sign(self, message: bytes) -> str:
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()

    def verify(self, message: bytes, signature: str) -> bool:
        if not signature:
            return False
        return hmac.compare_digest(self.sign(message), signature)


class SigningUnavailable(RuntimeError):
    """Asymmetric signing was requested but cannot be provided.

    Raised when the optional ``cryptography`` package is missing or the key
    material cannot be parsed. Callers degrade to unsigned output and say so.
    """


def _load_cryptography_ed25519():
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as exc:  # pragma: no cover - exercised via monkeypatch
        raise SigningUnavailable(
            "Ed25519 signing needs the optional 'cryptography' package "
            "(pip install 'sandcastle-ai[security]')"
        ) from exc
    return ed25519


def _decode_seed(material: str) -> bytes | None:
    """Return a 32-byte Ed25519 seed from hex or base64 text, else None."""
    import base64
    import binascii

    text = material.strip()
    if len(text) == 64:
        try:
            return bytes.fromhex(text)
        except ValueError:
            pass
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw if len(raw) == 32 else None


class Ed25519Signer(AuditSigner):
    """Ed25519 signer for audit checkpoints (optional ``cryptography`` extra).

    Built from a private key (signs and verifies) or a public key only
    (verifies). Signatures are hex; ``key_id`` is the first 16 hex characters
    of SHA-256 over the raw 32-byte public key, so a verifier can tell which
    key a checkpoint claims without trusting anything else in the record.
    """

    alg = "ed25519"

    def __init__(self, private_key=None, public_key=None) -> None:
        if private_key is None and public_key is None:
            raise ValueError("Ed25519Signer needs a private or a public key")
        self._private = private_key
        self._public = public_key if public_key is not None else private_key.public_key()

    @classmethod
    def from_private_material(cls, material: str | bytes) -> "Ed25519Signer":
        ed25519 = _load_cryptography_ed25519()
        from cryptography.hazmat.primitives import serialization

        text = material.decode() if isinstance(material, bytes) else material
        try:
            if "BEGIN" in text:
                key = serialization.load_pem_private_key(text.encode(), password=None)
                if not isinstance(key, ed25519.Ed25519PrivateKey):
                    raise SigningUnavailable("audit signing key is not an Ed25519 key")
            else:
                seed = _decode_seed(text)
                if seed is None:
                    raise SigningUnavailable(
                        "audit signing key must be a PEM Ed25519 private key or a "
                        "32-byte seed as hex/base64"
                    )
                key = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
        except SigningUnavailable:
            raise
        except Exception as exc:
            raise SigningUnavailable(f"unreadable audit signing key: {exc}") from exc
        return cls(private_key=key)

    @classmethod
    def from_public_material(cls, material: str | bytes) -> "Ed25519Signer":
        ed25519 = _load_cryptography_ed25519()
        from cryptography.hazmat.primitives import serialization

        text = material.decode() if isinstance(material, bytes) else material
        try:
            if "BEGIN" in text:
                key = serialization.load_pem_public_key(text.encode())
                if not isinstance(key, ed25519.Ed25519PublicKey):
                    raise SigningUnavailable("public key is not an Ed25519 key")
            else:
                raw = _decode_seed(text)
                if raw is None:
                    raise SigningUnavailable("public key must be PEM or 32 raw bytes as hex/base64")
                key = ed25519.Ed25519PublicKey.from_public_bytes(raw)
        except SigningUnavailable:
            raise
        except Exception as exc:
            raise SigningUnavailable(f"unreadable public key: {exc}") from exc
        return cls(public_key=key)

    @property
    def can_sign(self) -> bool:
        return self._private is not None

    def public_key_raw(self) -> bytes:
        from cryptography.hazmat.primitives import serialization

        return self._public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)

    def public_key_pem(self) -> str:
        from cryptography.hazmat.primitives import serialization

        return self._public.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode()

    @property
    def key_id(self) -> str:
        return hashlib.sha256(self.public_key_raw()).hexdigest()[:16]

    def sign(self, message: bytes) -> str:
        if self._private is None:
            raise SigningUnavailable("this Ed25519 key is verify-only (public key)")
        return self._private.sign(message).hex()

    def verify(self, message: bytes, signature: str) -> bool:
        if not signature:
            return False
        try:
            self._public.verify(bytes.fromhex(signature), message)
            return True
        except Exception:
            return False


def get_checkpoint_signer() -> tuple[Ed25519Signer | None, str]:
    """Return (signer, status) for audit checkpoints.

    The key comes from ``audit_signing_key`` (environment) or the file at
    ``audit_signing_key_file`` - never from the database. ``status`` is a
    human-readable reason when no signer is available, so callers can report
    plainly why checkpoints are unsigned.
    """
    from pathlib import Path

    from sandcastle.config import settings

    material = getattr(settings, "audit_signing_key", "") or ""
    key_file = getattr(settings, "audit_signing_key_file", "") or ""
    if not material and key_file:
        try:
            material = Path(key_file).expanduser().read_text()
        except OSError as exc:
            return None, f"unsigned: cannot read audit_signing_key_file ({exc.strerror})"
    if not material:
        return None, "unsigned: no audit signing key configured"
    try:
        return Ed25519Signer.from_private_material(material), "signed"
    except SigningUnavailable as exc:
        return None, f"unsigned: {exc}"


# Registry of available backends by algorithm identifier. An asymmetric
# backend registers itself here (alg -> constructor taking the key material).
_BACKENDS: dict[str, type[AuditSigner]] = {
    HmacSigner.alg: HmacSigner,
}


def get_signer(key: str | None = None) -> AuditSigner | None:
    """Return the configured signer, or None when no audit key is set.

    *key* overrides the ``audit_key`` setting (used by the verify CLI's
    ``--key`` flag and by tests).
    """
    if key is None:
        from sandcastle.config import settings

        key = getattr(settings, "audit_key", "") or ""
    if not key:
        return None
    return HmacSigner(key)


def get_verifier(alg: str, key: str | None = None) -> AuditSigner | None:
    """Return a verifier for *alg*, or None when the backend or key is missing."""
    backend = _BACKENDS.get(alg)
    if backend is None:
        logger.warning("Unknown audit signature algorithm: %s", alg)
        return None
    if key is None:
        from sandcastle.config import settings

        key = getattr(settings, "audit_key", "") or ""
    if not key:
        return None
    try:
        return backend(key)
    except Exception as exc:
        logger.error("Failed to initialize %s verifier: %s", alg, exc)
        return None
