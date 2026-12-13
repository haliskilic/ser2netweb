"""The configuration backups an archive destination receives: encrypted, never in clear, and
nothing on this node can decrypt them.

An admin sets a passphrase (Settings -> Traffic history -> Archive destinations). It is
turned into an X25519 key pair (scrypt: a random salt, N = 2^17, r = 8, p = 1, the 32 bytes
it gives are the private key); ser2netweb keeps **only the public key** (config.json's
history.archive.backup_secret, with the salt and scrypt's parameters), forgets the
passphrase and the private key, and encrypts each backup to that public key as `age` does:
a new ephemeral X25519 key, its shared secret with the public key through HKDF-SHA256 into
an AES-256-GCM key. A file is

    "S2NWBAK2" | kdf 1 (scrypt) | log2(N) | r | p | salt (16) | recipient public key (32)
    | ephemeral public key (32) | nonce (12) | ciphertext | tag (16)

with everything before the ciphertext as the associated data, so the header can't be
changed unnoticed. Decrypting needs the passphrase (it gives the private key again):

    ser2netweb backup decrypt config-....json.enc [-o config.json] [--passphrase-file F]

(the passphrase is asked for when no file gives it). config.json, its backups and a copy of
the data folder hold nothing that decrypts a backup. The session key (secret_key) is left
out of what is sent, as a downloaded backup leaves it out. Without the passphrase nobody,
not ser2netweb either, can read a backup: keep it somewhere safe.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import struct
import sys
from typing import Any, Optional

MAGIC = b"S2NWBAK2"
KDF_SCRYPT = 1
LOG2_N, R, P = 17, 8, 1
# what a file may ask of decrypt (a changed header must not make it allocate or spin)
LOG2_N_RANGE = (10, 18)
SALT_LEN, KEY_LEN, NONCE_LEN, TAG_LEN = 16, 32, 12, 16
HEADER = struct.Struct(">8sBBBB16s32s32s12s")
INFO = b"ser2netweb configuration backup v2"
PASSPHRASE_MIN, PASSPHRASE_MAX = 10, 1024
EXTENSION = "json.enc"


class DecryptError(ValueError):
    """Not a backup file of ser2netweb, or the wrong passphrase (or a changed file)."""


def missing() -> Optional[Any]:
    """optional.Problem when the cryptography package can't be used, else None."""
    from ... import optional

    _mod, problem = optional.load("cryptography.hazmat.primitives.asymmetric.x25519",
                                  "cryptography", "cryptography")
    return problem


def passphrase_problem(passphrase: Any) -> Optional[str]:
    from ...i18n import _

    if not isinstance(passphrase, str) or not PASSPHRASE_MIN <= len(passphrase) <= PASSPHRASE_MAX:
        return _("The backup passphrase has {0} to {1} characters.").format(PASSPHRASE_MIN,
                                                                          PASSPHRASE_MAX)
    return None


def _private(passphrase: str, salt: bytes, log2_n: int, r: int, p: int) -> Any:
    """The X25519 private key a passphrase gives (scrypt). Raises DecryptError for
    parameters this version does not take."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    if not (LOG2_N_RANGE[0] <= log2_n <= LOG2_N_RANGE[1]) or (r, p) != (R, P):
        raise DecryptError("an encrypted backup with scrypt parameters this version does not "
                           "take (a newer ser2netweb, or a changed file)")
    try:
        seed = Scrypt(salt=salt, length=KEY_LEN, n=1 << log2_n, r=r, p=p).derive(
            passphrase.encode("utf-8"))
    except (ValueError, MemoryError) as e:
        raise DecryptError(f"the key can't be derived: {e}") from None
    return X25519PrivateKey.from_private_bytes(seed)


def _raw_public(key: Any) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def derive(passphrase: str, log2_n: int = LOG2_N, r: int = R, p: int = P,
           salt: Optional[bytes] = None) -> dict[str, Any]:
    """What config.json keeps of a passphrase (the backup_secret): {"kdf": "scrypt",
    "salt", "log2_n", "r", "p", "public"} (hex) — the public key only, nothing that
    decrypts. Blocking: about a second of CPU. Needs cryptography."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    salt = salt if salt is not None else secrets.token_bytes(SALT_LEN)
    seed = Scrypt(salt=salt, length=KEY_LEN, n=1 << log2_n, r=r, p=p).derive(
        passphrase.encode("utf-8"))
    public = _raw_public(X25519PrivateKey.from_private_bytes(seed).public_key())
    return {"kdf": "scrypt", "salt": salt.hex(), "log2_n": log2_n, "r": r, "p": p,
            "public": public.hex()}


def secret_problem(secret: Any) -> Optional[str]:
    """Why a backup_secret can't be used (None when it can)."""
    if not isinstance(secret, dict) or secret.get("kdf") != "scrypt":
        return "not a backup key"
    try:
        salt, public = bytes.fromhex(secret["salt"]), bytes.fromhex(secret["public"])
        log2_n, r, p = int(secret["log2_n"]), int(secret["r"]), int(secret["p"])
    except (KeyError, TypeError, ValueError):
        return "not a backup key"
    if len(salt) != SALT_LEN or len(public) != KEY_LEN or not (
            1 <= log2_n <= 30 and 1 <= r <= 255 and 1 <= p <= 255):
        return "not a backup key"
    if "key" in secret:
        return "a key of an earlier draft that decrypts on its own: set the passphrase again"
    return None


def _aead_key(shared: bytes, ephemeral: bytes, recipient: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=KEY_LEN, salt=ephemeral + recipient,
                info=INFO).derive(shared)


def encrypt(data: bytes, secret: dict[str, Any]) -> bytes:
    """`data` encrypted to the backup_secret's public key (see the module docstring).
    Needs cryptography."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import (X25519PrivateKey,
                                                                  X25519PublicKey)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if secret_problem(secret):
        raise ValueError("no backup key")
    recipient = bytes.fromhex(secret["public"])
    eph = X25519PrivateKey.generate()
    eph_public = _raw_public(eph.public_key())
    shared = eph.exchange(X25519PublicKey.from_public_bytes(recipient))
    nonce = secrets.token_bytes(NONCE_LEN)
    header = HEADER.pack(MAGIC, KDF_SCRYPT, int(secret["log2_n"]), int(secret["r"]),
                         int(secret["p"]), bytes.fromhex(secret["salt"]), recipient,
                         eph_public, nonce)
    return header + AESGCM(_aead_key(shared, eph_public, recipient)).encrypt(nonce, data,
                                                                             header)


def decrypt(blob: bytes, passphrase: str) -> bytes:
    """A backup file decrypted with the passphrase. Raises DecryptError. Needs
    cryptography."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(blob) < HEADER.size + TAG_LEN or blob[:len(MAGIC)] != MAGIC:
        if blob[:7] == MAGIC[:7]:
            raise DecryptError("an encrypted backup of another format (an earlier or newer "
                               "ser2netweb)")
        raise DecryptError("not an encrypted ser2netweb configuration backup")
    _magic, kdf, log2_n, r, p, salt, recipient, eph_public, nonce = \
        HEADER.unpack(blob[:HEADER.size])
    if kdf != KDF_SCRYPT:
        raise DecryptError("an encrypted backup of an unknown kind (a newer ser2netweb?)")
    private = _private(passphrase, salt, log2_n, r, p)
    if _raw_public(private.public_key()) != recipient:
        raise DecryptError("wrong passphrase (it gives another key than the one this backup "
                           "was encrypted to)")
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(eph_public))
        return AESGCM(_aead_key(shared, eph_public, recipient)).decrypt(
            nonce, blob[HEADER.size:], blob[:HEADER.size])
    except (InvalidTag, ValueError):
        raise DecryptError("the file was changed (its tag does not match)") from None


def without_session_key(data: bytes) -> bytes:
    """config.json without secret_key, the session key (as a downloaded backup leaves it
    out: a restore never takes it from a backup)."""
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return data
    if not isinstance(doc, dict) or "secret_key" not in doc:
        return data
    del doc["secret_key"]
    return json.dumps(doc, indent=2, ensure_ascii=False).encode("utf-8")


# ---------------------------------------------------------------------------- the command
def main(argv: list[str]) -> int:
    """`ser2netweb backup decrypt FILE [-o OUT] [--passphrase-file F] [--force]`: 0 done,
    1 wrong passphrase / not a backup / a changed file, 2 usage, a file that can't be read
    or written, or cryptography missing."""
    ap = argparse.ArgumentParser(
        prog="ser2netweb backup",
        description="Configuration backups an archive destination received (encrypted).")
    sub = ap.add_subparsers(dest="command", required=True)
    dec = sub.add_parser("decrypt", help="decrypt a backup with the backup passphrase",
                         description="Decrypt a configuration backup (.json.enc) that "
                         "ser2netweb sent to an archive destination.")
    dec.add_argument("file", help="the encrypted backup (.json.enc)")
    dec.add_argument("-o", "--output", help="where to write the configuration (default: the "
                     "file's name without .enc; - for the standard output)")
    dec.add_argument("--passphrase-file", help="read the passphrase from this file's first "
                     "line (- for the standard input) instead of asking for it")
    dec.add_argument("--force", action="store_true", help="write over an existing output")
    args = ap.parse_args(argv)
    problem = missing()
    if problem is not None:
        print(f"ser2netweb backup: {problem}", file=sys.stderr)
        return 2
    try:
        with open(args.file, "rb") as fh:
            blob = fh.read()
    except OSError as e:
        print(f"ser2netweb backup: {args.file}: {e.strerror or e}", file=sys.stderr)
        return 2
    out = args.output or (args.file[:-4] if args.file.endswith(".enc") else args.file + ".json")
    if out != "-" and os.path.exists(out) and not args.force:
        print(f"ser2netweb backup: {out} exists (--force writes over it, -o names another "
              "file)", file=sys.stderr)
        return 2
    try:
        if args.passphrase_file == "-":  # noqa: S105 - a file name, not a password
            passphrase = sys.stdin.readline().rstrip("\r\n")
        elif args.passphrase_file:
            with open(args.passphrase_file, encoding="utf-8") as fh:
                passphrase = fh.readline().rstrip("\r\n")
        else:
            passphrase = getpass.getpass("Backup passphrase: ")
    except (OSError, EOFError, KeyboardInterrupt) as e:
        print(f"ser2netweb backup: no passphrase: {e}", file=sys.stderr)
        return 2
    try:
        data = decrypt(blob, passphrase)
    except DecryptError as e:
        print(f"ser2netweb backup: {args.file}: {e}", file=sys.stderr)
        return 1
    if out == "-":
        sys.stdout.buffer.write(data)
        sys.stdout.flush()
        return 0
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # (secrets inside)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    except OSError as e:
        print(f"ser2netweb backup: {out}: {e.strerror or e}", file=sys.stderr)
        return 2
    print(f"{out}: the configuration ({len(data)} bytes). To use it, put it in place of "
          "config.json while ser2netweb is stopped (it has no session key: a new one is "
          "made at the start, and everyone signs in again).", file=sys.stderr)
    return 0


__all__ = ["MAGIC", "EXTENSION", "DecryptError", "missing", "passphrase_problem", "derive",
           "secret_problem", "encrypt", "decrypt", "without_session_key", "main"]
