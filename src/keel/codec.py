"""Strict JSON, immutable publication and the offline approval authority."""

import hashlib
import json
import math
import os
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


def require(condition, message):
    if not condition:
        raise ValueError(message)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def decode(raw):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate JSON key")
        return result

    def finite(number):
        value = float(number)
        require(math.isfinite(value), "non-finite number")
        return value

    text = raw.decode("utf8") if isinstance(raw, bytes) else raw
    obj = json.loads(text, object_pairs_hook=unique, parse_float=finite, parse_constant=finite)
    if "\\u" in text:
        encode(obj).encode()  # Reject unpaired surrogate escapes before any dispatch.
    return obj


def digest(raw):
    return hashlib.sha256(raw if isinstance(raw, bytes) else encode(raw).encode()).hexdigest()


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(path, raw):
    """Link a complete private inode exactly once, including across concurrent writers."""
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(raw)
        tmp.flush()
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            require(not path.is_symlink() and path.read_bytes() == raw, "conflicting immutable file")
    sync_dir(path.parent)


def keygen(path):
    key = Ed25519PrivateKey.generate()
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(key.private_bytes_raw())
        stream.flush()
        os.fsync(stream.fileno())
    sync_dir(Path(path).parent)
    return {"public": key.public_key().public_bytes_raw().hex()}


def verify(public, message, signature):
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify(
            bytes.fromhex(signature), encode(message).encode()
        )
    except InvalidSignature as error:
        raise ValueError("invalid approval signature") from error


def sign(path, public, message):
    key = Ed25519PrivateKey.from_private_bytes(Path(path).read_bytes())
    signature = key.sign(encode(message).encode()).hex()
    verify(public, message, signature)
    return signature
