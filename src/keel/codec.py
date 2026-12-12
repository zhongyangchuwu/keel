"""Strict JSON, immutable publication and the offline approval authority."""

import hashlib
import json
import math
import os
import stat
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
    path = Path(path)
    public_file = Path(str(path) + ".pub")
    if public_file.exists() or public_file.is_symlink():
        raise FileExistsError(f"public key already exists: {public_file}")
    key = Ed25519PrivateKey.generate()
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(key.private_bytes_raw())
        stream.flush()
        os.fsync(stream.fileno())
    public = key.public_key().public_bytes_raw().hex()
    publish(public_file, (public + "\n").encode())
    return dict(public=public, public_file=str(public_file))


def verify(public, message, signature):
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify(
            bytes.fromhex(signature), encode(message).encode()
        )
    except InvalidSignature as error:
        raise ValueError("invalid approval signature") from error


def sign(path, public, message):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and not info.st_mode & 0o077,
            "signing key must be a private, singly linked file owned by you (chmod 600)",
        )
        key = Ed25519PrivateKey.from_private_bytes(stream.read(33))
    signature = key.sign(encode(message).encode()).hex()
    verify(public, message, signature)
    return signature
