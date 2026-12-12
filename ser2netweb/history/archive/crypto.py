"""The configuration backups an archive destination receives: encrypted, never in clear.

An admin sets a passphrase (Settings -> Traffic history -> Archive destinations); ser2netweb
keeps only the key derived from it (scrypt: a random salt, N = 2^17, r = 8, p = 1; in
config.json's history.archive.backup_secret, a secret like the other passwords there) and
encrypts each backup with AES-256-GCM (the cryptography package) under a new random nonce.
A file is

    "S2NWBAK1" | kdf 1 (scrypt) | log2(N) | r | p | salt (16 bytes) | nonce (12 bytes)
    | ciphertext | tag (16 bytes)

with everything before the ciphertext as the associated data, so the header can't be
changed unnoticed. Decrypting needs only the passphrase and the file:

    ser2netweb backup decrypt config-....json.enc [-o config.json] [--passphrase-file F]

(the passphrase is asked for when no file gives it). Without the passphrase nobody, not
ser2netweb either, can read a backup: keep it somewhere safe.
"""
from __future__ import annotations

import argparse
import getpass
import os
import secrets
import struct
import sys
from typing import Any, Optional

MAGIC = b"S2NWBAK1"
KDF_SCRYPT = 1
LOG2_N, R, P = 17, 8, 1
SALT_LEN, NONCE_LEN, KEY_LEN, TAG_LEN = 16, 12, 32, 16
HEADER = struct.Struct(">8sBBBB16s12s")
PASSPHRASE_MIN, PASSPHRASE_MAX = 10, 1024
EXTENSION = "json.enc"


class DecryptError(ValueError):
    """Not a backup file of ser2netweb, or the wrong passphrase (or a changed file)."""


def missing() -> Optional[Any]:
    """optional.Problem when the cryptography package can't be used, else None."""
    from ... import optional

    _mod, problem = optional.load("cryptography.hazmat.primitives.ciphers.aead",
                                  "cryptography", "cryptography")
    return problem


def passphrase_problem(passphrase: Any) -> Optional[str]:
    from ...i18n import _

    if not isinstance(passphrase, str) or not PASSPHRASE_MIN <= len(passphrase) <= PASSPHRASE_MAX:
        return _("The backup passphrase has {0} to {1} characters.").format(PASSPHRASE_MIN,
                                                                          PASSPHRASE_MAX)
    return None


def _scrypt(passphrase: bytes, salt: bytes, log2_n: int, r: int, p: int) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    return Scrypt(salt=salt, length=KEY_LEN, n=1 << log2_n, r=r, p=p).derive(passphrase)


def derive(passphrase: str, log2_n: int = LOG2_N, r: int = R, p: int = P,
           salt: Optional[bytes] = None) -> dict[str, Any]:
    """What config.json keeps of a passphrase (the backup_secret): {"kdf": "scrypt",
    "salt", "log2_n", "r", "p", "key"} (hex). Blocking: about a second of CPU. Needs
    cryptography."""
    salt = salt if salt is not None else secrets.token_bytes(SALT_LEN)
    key = _scrypt(passphrase.encode("utf-8"), salt, log2_n, r, p)
    return {"kdf": "scrypt", "salt": salt.hex(), "log2_n": log2_n, "r": r, "p": p,
            "key": key.hex()}


def secret_problem(secret: Any) -> Optional[str]:
    """Why a backup_secret can't be used ("" / None when it can)."""
    if not isinstance(secret, dict) or secret.get("kdf") != "scrypt":
        return "not a scrypt key"
    try:
        salt, key = bytes.fromhex(secret["salt"]), bytes.fromhex(secret["key"])
        log2_n, r, p = int(secret["log2_n"]), int(secret["r"]), int(secret["p"])
    except (KeyError, TypeError, ValueError):
        return "not a scrypt key"
    if len(salt) != SALT_LEN or len(key) != KEY_LEN or not (1 <= log2_n <= 30 and
                                                            1 <= r <= 255 and 1 <= p <= 255):
        return "not a scrypt key"
    return None


def encrypt(data: bytes, secret: dict[str, Any]) -> bytes:
    """`data` encrypted with the backup_secret (see the module docstring). Needs
    cryptography."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if secret_problem(secret):
        raise ValueError("no backup key")
    header = HEADER.pack(MAGIC, KDF_SCRYPT, int(secret["log2_n"]), int(secret["r"]),
                         int(secret["p"]), bytes.fromhex(secret["salt"]),
                         secrets.token_bytes(NONCE_LEN))
    nonce = header[-NONCE_LEN:]
    return header + AESGCM(bytes.fromhex(secret["key"])).encrypt(nonce, data, header)


def decrypt(blob: bytes, passphrase: str) -> bytes:
    """A backup file decrypted with the passphrase. Raises DecryptError. Needs
    cryptography."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(blob) < HEADER.size + TAG_LEN or blob[:len(MAGIC)] != MAGIC:
        raise DecryptError("not an encrypted ser2netweb configuration backup")
    magic, kdf, log2_n, r, p, salt, nonce = HEADER.unpack(blob[:HEADER.size])
    if kdf != KDF_SCRYPT or not (1 <= log2_n <= 30):
        raise DecryptError("an encrypted backup of an unknown kind (a newer ser2netweb?)")
    key = _scrypt(passphrase.encode("utf-8"), salt, log2_n, r, p)
    try:
        return AESGCM(key).decrypt(nonce, blob[HEADER.size:], blob[:HEADER.size])
    except InvalidTag:
        raise DecryptError("wrong passphrase, or the file was changed") from None


# ---------------------------------------------------------------------------- the command
def main(argv: list[str]) -> int:
    """`ser2netweb backup decrypt FILE [-o OUT] [--passphrase-file F] [--force]`: 0 done,
    1 wrong passphrase / not a backup, 2 usage, a file that can't be read or written, or
    cryptography missing."""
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
          "config.json while ser2netweb is stopped.", file=sys.stderr)
    return 0


__all__ = ["MAGIC", "EXTENSION", "DecryptError", "missing", "passphrase_problem", "derive",
           "secret_problem", "encrypt", "decrypt", "main"]
