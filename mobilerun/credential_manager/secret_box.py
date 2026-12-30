"""At-rest encryption for credential values.

Encrypted values use the marker prefix ``enc:v1:`` followed by a URL-safe
base64 blob containing a 12-byte AES-GCM nonce and ciphertext. Plaintext
values remain accepted so existing credential files keep working and can be
encrypted in place incrementally.

The 256-bit master key is resolved from (in priority order):

1. ``MOBILERUN_CREDENTIAL_KEY`` — base64url or hex encoded key
2. ``MOBILERUN_CREDENTIAL_KEY_FILE`` — path to a key file
3. ``credentials.key`` next to the credentials file
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
import stat
from pathlib import Path
from typing import Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger("mobilerun")

ENCRYPTED_PREFIX = "enc:v1:"
ENV_KEY = "MOBILERUN_CREDENTIAL_KEY"
ENV_KEY_FILE = "MOBILERUN_CREDENTIAL_KEY_FILE"
DEFAULT_KEY_FILENAME = "credentials.key"
KEY_BYTES = 32
NONCE_BYTES = 12
_AAD = b"mobilerun-credentials-v1"


class CredentialDecryptionError(RuntimeError):
    """Raised when an encrypted credential cannot be decrypted."""


def is_encrypted(value: object) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


def parse_key(raw: str) -> bytes:
    """Parse a base64url or hex encoded 256-bit key."""
    text = raw.strip()
    if not text:
        raise ValueError("credential key is empty")
    if len(text) == KEY_BYTES * 2:
        try:
            key = bytes.fromhex(text)
        except ValueError:
            key = None
        if key is not None and len(key) == KEY_BYTES:
            return key
    padded = text + "=" * (-len(text) % 4)
    try:
        key = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("credential key is not valid base64url or hex") from exc
    if len(key) != KEY_BYTES:
        raise ValueError(
            f"credential key must decode to {KEY_BYTES} bytes, got {len(key)}"
        )
    return key


def encode_key(key: bytes) -> str:
    if len(key) != KEY_BYTES:
        raise ValueError(f"credential key must be {KEY_BYTES} bytes")
    return base64.urlsafe_b64encode(key).decode("ascii").rstrip("=")


def generate_key() -> bytes:
    return os.urandom(KEY_BYTES)


def encrypt_value(plaintext: str, key: bytes) -> str:
    if is_encrypted(plaintext):
        return plaintext
    nonce = os.urandom(NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), _AAD)
    token = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
    return ENCRYPTED_PREFIX + token


def decrypt_value(value: str, key: bytes) -> str:
    if not is_encrypted(value):
        return value
    token = value[len(ENCRYPTED_PREFIX) :]
    try:
        blob = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (binascii.Error, ValueError) as exc:
        raise CredentialDecryptionError("encrypted credential is malformed") from exc
    if len(blob) <= NONCE_BYTES:
        raise CredentialDecryptionError("encrypted credential is malformed")
    nonce, ciphertext = blob[:NONCE_BYTES], blob[NONCE_BYTES:]
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, _AAD)
    except InvalidTag as exc:
        raise CredentialDecryptionError(
            "could not decrypt credential (wrong key or corrupted value)"
        ) from exc
    return plaintext.decode("utf-8")


def _warn_if_insecure_key_file(path: Path) -> None:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return
    if mode & 0o077:
        logger.warning(
            "Credential key file %s is accessible by others (mode %o); "
            "run chmod 600 on it",
            path,
            mode,
        )


def _read_key_file(path: Path) -> bytes:
    if not path.exists():
        raise FileNotFoundError(f"Credential key file not found: {path}")
    _warn_if_insecure_key_file(path)
    return parse_key(path.read_text(encoding="utf-8"))


def resolve_key_path(
    *,
    credentials_path: Optional[Path] = None,
    key_file: Optional[str] = None,
) -> Path:
    if key_file:
        return Path(key_file).expanduser()
    env_key_file = os.environ.get(ENV_KEY_FILE)
    if env_key_file:
        return Path(env_key_file).expanduser()
    if credentials_path is not None:
        return credentials_path.expanduser().parent / DEFAULT_KEY_FILENAME
    return Path.cwd() / "config" / DEFAULT_KEY_FILENAME


def load_master_key(
    *,
    credentials_path: Optional[Path] = None,
    key_file: Optional[str] = None,
) -> Optional[bytes]:
    """Resolve the master key, returning None when no key is configured."""
    env_key = os.environ.get(ENV_KEY)
    if env_key:
        return parse_key(env_key)
    path = resolve_key_path(
        credentials_path=credentials_path,
        key_file=key_file,
    )
    if os.environ.get(ENV_KEY_FILE) or key_file:
        # Explicitly configured key files must exist.
        return _read_key_file(path)
    if not path.exists():
        return None
    return _read_key_file(path)


def ensure_key_file(path: Path) -> bytes:
    """Load an existing key file or atomically create one with mode 0600."""
    if path.exists():
        return _read_key_file(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = generate_key()
    payload = (encode_key(key) + "\n").encode("ascii")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    return key
