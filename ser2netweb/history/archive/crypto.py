"""The configuration backups an archive destination receives: encrypted and authenticated,
never in clear, and nothing on this node can decrypt them.

An admin sets a passphrase (Settings -> Traffic history -> Archive destinations). It is
turned into an X25519 key pair (scrypt: a random salt, N = 2^17, r = 8, p = 1, of the
passphrase in Unicode NFC; the 32 bytes it gives are the private key); ser2netweb keeps
**only the public key** (config.json's history.archive.backup_secret, with the salt and
scrypt's parameters) and forgets the passphrase and the private key. Next to it the node
keeps its **recovery key**: 32 random bytes made once (a new passphrase keeps it), a secret
of config.json, so it leaves the node only inside the encrypted backups. Each backup is
encrypted to the public key as `age` does — a new ephemeral X25519 key and its shared
secret with the public key — but the AES-256-GCM key comes from HKDF-SHA256 of the shared
secret *and the recovery key*, with the whole header in HKDF's info and as the associated
data. So a backup can't be read without the passphrase, and can't be made (or changed)
without the recovery key: whoever reads the backups on a destination sees the public key
in every header, but can't make one that decrypts. A file is

    "S2NWBAK3" | kdf 1 (scrypt) | log2(N) | r | p | salt (16) | recipient public key (32)
    | recovery key id (8) | ephemeral public key (32) | nonce (12) | ciphertext | tag (16)

Decrypting needs the passphrase and the recovery key:

    ser2netweb backup decrypt config-....json.enc [-o config.json] [--passphrase-file F]
        [--recovery-key-file F | --config config.json]

The recovery key comes from a file, from a config.json that has it (the node's own, while
it still has it: the default), or is asked for. For the day the node is lost, keep the
passphrase and the recovery key (`ser2netweb backup recovery-key`, or Settings -> Archive
destinations -> Show the recovery key) somewhere safe, apart from the backups: without both
nobody, not ser2netweb either, can read a backup. Whoever has config.json (the node itself, a
copy of its data folder, a decrypted backup) can make backups that decrypt; nobody else can.
The session key (secret_key) is left out of what is sent, as a downloaded backup leaves it
out.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import secrets
import struct
import sys
import tempfile
import unicodedata
from typing import Any, Optional

MAGIC = b"S2NWBAK3"
KDF_SCRYPT = 1
LOG2_N, R, P = 17, 8, 1
# what a file may ask of decrypt (a changed header must not make it allocate or spin)
LOG2_N_RANGE = (10, 18)
SALT_LEN, KEY_LEN, NONCE_LEN, TAG_LEN, ID_LEN = 16, 32, 12, 16, 8
HEADER = struct.Struct(">8sBBBB16s32s8s32s12s")
INFO = b"ser2netweb configuration backup v3"
ID_INFO = b"ser2netweb backup recovery key id"
PASSPHRASE_MIN, PASSPHRASE_MAX = 10, 1024
BACKUP_MAX = 64 * 1024 * 1024       # a config.json is far smaller: larger is no backup
EXTENSION = "json.enc"


class DecryptError(ValueError):
    """Not a backup file of ser2netweb, the wrong passphrase or recovery key, or a changed
    file."""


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


def _seed(passphrase: str, salt: bytes, log2_n: int, r: int, p: int) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    text = unicodedata.normalize("NFC", passphrase)   # (a web form and a terminal agree)
    return Scrypt(salt=salt, length=KEY_LEN, n=1 << log2_n, r=r, p=p).derive(
        text.encode("utf-8"))


def _private(passphrase: str, salt: bytes, log2_n: int, r: int, p: int) -> Any:
    """The X25519 private key a passphrase gives (scrypt). Raises DecryptError for
    parameters this version does not take."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    if not (LOG2_N_RANGE[0] <= log2_n <= LOG2_N_RANGE[1]) or (r, p) != (R, P):
        raise DecryptError("an encrypted backup with scrypt parameters this version does not "
                           "take (a newer ser2netweb, or a changed file)")
    try:
        seed = _seed(passphrase, salt, log2_n, r, p)
    except (ValueError, MemoryError) as e:
        raise DecryptError(f"the key can't be derived: {e}") from None
    return X25519PrivateKey.from_private_bytes(seed)


def _raw_public(key: Any) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def recovery_id(auth: bytes) -> bytes:
    """The 8 bytes a backup's header names its recovery key by (decrypts nothing)."""
    return hashlib.sha256(ID_INFO + auth).digest()[:ID_LEN]


def derive(passphrase: str, log2_n: Optional[int] = None, salt: Optional[bytes] = None,
           auth: Optional[str] = None) -> dict[str, Any]:
    """What config.json keeps of a passphrase (the backup_secret): {"kdf": "scrypt",
    "salt", "log2_n", "r", "p", "public", "auth"} (hex) — the public key, nothing that
    decrypts, and the recovery key `auth` (kept from the passphrase before, else new).
    Blocking: about a second of CPU and 128 MB. Needs cryptography."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    log2_n = LOG2_N if log2_n is None else log2_n
    salt = salt if salt is not None else secrets.token_bytes(SALT_LEN)
    seed = _seed(passphrase, salt, log2_n, R, P)
    public = _raw_public(X25519PrivateKey.from_private_bytes(seed).public_key())
    if auth is None or _auth_of(auth) is None:
        auth = secrets.token_bytes(KEY_LEN).hex()
    return {"kdf": "scrypt", "salt": salt.hex(), "log2_n": log2_n, "r": R, "p": P,
            "public": public.hex(), "auth": auth}


def _auth_of(value: Any) -> Optional[bytes]:
    try:
        raw = bytes.fromhex(value) if isinstance(value, str) else b""
    except ValueError:
        return None
    return raw if len(raw) == KEY_LEN else None


def secret_problem(secret: Any) -> Optional[str]:
    """Why a backup_secret can't be used (None when it can): only what this version's
    decrypt takes."""
    if not isinstance(secret, dict) or secret.get("kdf") != "scrypt":
        return "not a backup key"
    if "key" in secret:
        return "a key of an earlier draft that decrypts on its own: set the passphrase again"
    try:
        salt, public = bytes.fromhex(secret["salt"]), bytes.fromhex(secret["public"])
        log2_n, r, p = int(secret["log2_n"]), int(secret["r"]), int(secret["p"])
    except (KeyError, TypeError, ValueError):
        return "not a backup key"
    if len(salt) != SALT_LEN or len(public) != KEY_LEN or not (
            LOG2_N_RANGE[0] <= log2_n <= LOG2_N_RANGE[1]) or (r, p) != (R, P):
        return "not a backup key"
    if _auth_of(secret.get("auth")) is None:
        return "a key of an earlier draft without a recovery key: set the passphrase again"
    return None


def recovery_text(secret: dict[str, Any]) -> str:
    """The recovery key as an admin writes it down: 64 hex digits in groups of 8."""
    raw = secret["auth"].lower()
    return "-".join(raw[i:i + 8] for i in range(0, len(raw), 8))


def parse_recovery(text: str) -> bytes:
    """A recovery key as typed (groups, spaces, upper case). Raises ValueError."""
    raw = re.sub(r"[\s\-:]", "", text or "")
    auth = _auth_of(raw)
    if auth is None:
        raise ValueError("a recovery key has 64 hexadecimal digits")
    return auth


def _aead_key(shared: bytes, auth: bytes, ephemeral: bytes, recipient: bytes,
              header: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=KEY_LEN, salt=ephemeral + recipient,
                info=INFO + header).derive(shared + auth)


def encrypt(data: bytes, secret: dict[str, Any]) -> bytes:
    """`data` encrypted to the backup_secret's public key and authenticated with its
    recovery key (see the module docstring). Needs cryptography."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import (X25519PrivateKey,
                                                                  X25519PublicKey)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if secret_problem(secret):
        raise ValueError("no backup key")
    recipient = bytes.fromhex(secret["public"])
    auth = bytes.fromhex(secret["auth"])
    eph = X25519PrivateKey.generate()
    eph_public = _raw_public(eph.public_key())
    shared = eph.exchange(X25519PublicKey.from_public_bytes(recipient))
    nonce = secrets.token_bytes(NONCE_LEN)
    header = HEADER.pack(MAGIC, KDF_SCRYPT, int(secret["log2_n"]), int(secret["r"]),
                         int(secret["p"]), bytes.fromhex(secret["salt"]), recipient,
                         recovery_id(auth), eph_public, nonce)
    key = _aead_key(shared, auth, eph_public, recipient, header)
    return header + AESGCM(key).encrypt(nonce, data, header)


def header_of(blob: bytes) -> dict[str, Any]:
    """What a backup's header says (no passphrase needed): {"log2_n", "r", "p", "public",
    "recovery_id"} (hex). Raises DecryptError when it is no backup of this version."""
    if blob[:len(MAGIC) - 1] != MAGIC[:-1]:
        raise DecryptError("not an encrypted ser2netweb configuration backup")
    if blob[:len(MAGIC)] != MAGIC:
        raise DecryptError("an encrypted backup of another format (an earlier or newer "
                           "ser2netweb)")
    if len(blob) < HEADER.size + TAG_LEN:
        raise DecryptError("the file is cut short (not a whole encrypted backup)")
    _magic, kdf, log2_n, r, p, salt, recipient, rid, _eph, _nonce = \
        HEADER.unpack(blob[:HEADER.size])
    if kdf != KDF_SCRYPT:
        raise DecryptError("an encrypted backup of an unknown kind (a newer ser2netweb?)")
    return {"log2_n": log2_n, "r": r, "p": p, "salt": salt.hex(), "public": recipient.hex(),
            "recovery_id": rid.hex()}


def decrypt(blob: bytes, passphrase: str, auth: bytes) -> bytes:
    """A backup file decrypted with the passphrase and the recovery key (raw bytes,
    parse_recovery). Raises DecryptError. Needs cryptography."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(blob) > BACKUP_MAX:
        raise DecryptError("too large to be a configuration backup")
    head = header_of(blob)
    _m, _k, log2_n, r, p, salt, recipient, rid, eph_public, nonce = \
        HEADER.unpack(blob[:HEADER.size])
    if recovery_id(auth) != rid:
        raise DecryptError("the recovery key is not the one this backup was made with (it "
                           f"names the key {head['recovery_id']})")
    private = _private(passphrase, salt, log2_n, r, p)
    if _raw_public(private.public_key()) != recipient:
        raise DecryptError("wrong passphrase (it gives another key than the one this backup "
                           "was encrypted to)")
    header = blob[:HEADER.size]
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(eph_public))
        key = _aead_key(shared, auth, eph_public, recipient, header)
        return AESGCM(key).decrypt(nonce, blob[HEADER.size:], header)
    except (InvalidTag, ValueError, OverflowError):
        raise DecryptError("the file was changed, or not made with this recovery key (its "
                           "tag does not match)") from None


def key_names(secret: dict[str, Any]) -> str:
    """The keys a backup is made with, as its .sha256 names them (no secret in it)."""
    return (f"public key {secret['public'][:16]}, recovery key id "
            f"{recovery_id(bytes.fromhex(secret['auth'])).hex()}")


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
def _secret_in(config_path: str) -> Optional[dict[str, Any]]:
    """config.json's backup_secret (None when it has none, or can't be read)."""
    try:
        with open(config_path, encoding="utf-8") as fh:
            doc = json.load(fh)
        secret = doc["history"]["archive"]["backup_secret"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return secret if isinstance(secret, dict) and _auth_of(secret.get("auth")) else None


def _read_line(path: str) -> str:
    if path == "-":
        return sys.stdin.readline().rstrip("\r\n")
    with open(path, encoding="utf-8") as fh:
        return fh.readline().rstrip("\r\n")


def _write_private(out: str, data: bytes) -> None:
    """`data` into `out` as a new file of mode 0600 (what was there is replaced, not
    written into: its mode does not carry over)."""
    folder = os.path.dirname(os.path.abspath(out))
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".backup.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            if os.name == "posix":
                os.fchmod(fh.fileno(), 0o600)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main(argv: list[str], default_config: Optional[str] = None) -> int:
    """`ser2netweb backup decrypt FILE [-o OUT] [--passphrase-file F] [--recovery-key-file F
    | --config C] [--force]` and `ser2netweb backup recovery-key [--config C]`: 0 done, 1
    wrong passphrase or recovery key / not a backup / a changed file, 2 usage, a file that
    can't be read or written, no recovery key, or cryptography missing. default_config: the
    node's config.json (cli: <data dir>/config.json)."""
    ap = argparse.ArgumentParser(
        prog="ser2netweb backup",
        description="Configuration backups an archive destination received (encrypted).")
    sub = ap.add_subparsers(dest="command", required=True)
    dec = sub.add_parser("decrypt", help="decrypt a backup with the backup passphrase and "
                         "the recovery key",
                         description="Decrypt a configuration backup (.json.enc) that "
                         "ser2netweb sent to an archive destination. It needs the backup "
                         "passphrase and the node's recovery key.")
    dec.add_argument("file", help="the encrypted backup (.json.enc)")
    dec.add_argument("-o", "--output", help="where to write the configuration (default: the "
                     "file's name without .enc; - for the standard output)")
    dec.add_argument("--passphrase-file", help="read the passphrase from this file's first "
                     "line (- for the standard input) instead of asking for it")
    dec.add_argument("--recovery-key-file", help="read the recovery key from this file's "
                     "first line (- for the standard input)")
    dec.add_argument("--config", help="take the recovery key from this config.json (default: "
                     "this node's, when it has the key the backup was made with)")
    dec.add_argument("--force", action="store_true", help="write over an existing output")
    rec = sub.add_parser("recovery-key", help="show this node's recovery key",
                         description="Show the recovery key of config.json's backup "
                         "passphrase: keep it with the passphrase, apart from the backups.")
    rec.add_argument("--config", help="the config.json (default: this node's)")
    args = ap.parse_args(argv)
    config_path = args.config or default_config
    if args.command == "recovery-key":
        secret = _secret_in(config_path) if config_path else None
        if secret is None:
            print(f"ser2netweb backup: {config_path or 'config.json'} has no backup "
                  "passphrase (so no recovery key)", file=sys.stderr)
            return 2
        print(recovery_text(secret))
        return 0
    problem = missing()
    if problem is not None:
        print(f"ser2netweb backup: {problem}", file=sys.stderr)
        return 2
    if args.passphrase_file == "-" and args.recovery_key_file == "-":  # noqa: S105
        print("ser2netweb backup: only one of the passphrase and the recovery key can come "
              "from the standard input", file=sys.stderr)
        return 2
    try:
        if os.path.getsize(args.file) > BACKUP_MAX:
            print(f"ser2netweb backup: {args.file}: too large to be a configuration backup",
                  file=sys.stderr)
            return 1
        with open(args.file, "rb") as fh:
            blob = fh.read()
    except OSError as e:
        print(f"ser2netweb backup: {args.file}: {e.strerror or e}", file=sys.stderr)
        return 2
    try:
        head = header_of(blob)
    except DecryptError as e:
        print(f"ser2netweb backup: {args.file}: {e}", file=sys.stderr)
        return 1
    out = args.output or (args.file[:-4] if args.file.endswith(".enc") else args.file + ".json")
    if out != "-" and os.path.exists(out) and not args.force:
        print(f"ser2netweb backup: {out} exists (--force writes over it, -o names another "
              "file)", file=sys.stderr)
        return 2
    # the recovery key: a file, a config.json that has the one of the backup, or asked for
    auth: Optional[bytes] = None
    try:
        if args.recovery_key_file:
            auth = parse_recovery(_read_line(args.recovery_key_file))
        else:
            secret = _secret_in(config_path) if config_path else None
            if secret is not None and recovery_id(bytes.fromhex(secret["auth"])).hex() == \
                    head["recovery_id"]:
                auth = bytes.fromhex(secret["auth"])
            elif args.config:
                print(f"ser2netweb backup: {args.config} has not the recovery key this backup "
                      f"was made with (id {head['recovery_id']})", file=sys.stderr)
                return 1
            elif sys.stdin.isatty() and args.passphrase_file != "-":  # noqa: S105
                auth = parse_recovery(getpass.getpass(
                    f"Recovery key (id {head['recovery_id']}): "))
            else:
                print("ser2netweb backup: no recovery key: --recovery-key-file names the file "
                      "it is kept in, --config a config.json that has it", file=sys.stderr)
                return 2
    except ValueError as e:
        print(f"ser2netweb backup: the recovery key: {e}", file=sys.stderr)
        return 2
    except (OSError, EOFError, KeyboardInterrupt) as e:
        print(f"ser2netweb backup: no recovery key: {e}", file=sys.stderr)
        return 2
    try:
        if args.passphrase_file:
            passphrase = _read_line(args.passphrase_file)
        else:
            passphrase = getpass.getpass("Backup passphrase: ")
    except (OSError, EOFError, KeyboardInterrupt) as e:
        print(f"ser2netweb backup: no passphrase: {e}", file=sys.stderr)
        return 2
    try:
        data = decrypt(blob, passphrase, auth)
    except DecryptError as e:
        print(f"ser2netweb backup: {args.file}: {e}", file=sys.stderr)
        return 1
    if out == "-":
        sys.stdout.buffer.write(data)
        sys.stdout.flush()
        return 0
    try:
        _write_private(out, data)   # (secrets inside)
    except OSError as e:
        print(f"ser2netweb backup: {out}: {e.strerror or e}", file=sys.stderr)
        return 2
    print(f"{out}: the configuration ({len(data)} bytes), made by a node that had this "
          "recovery key and encrypted to this passphrase. To use it, put it in place of "
          "config.json while ser2netweb is stopped (it has no session key: a new one is "
          "made at the start, and everyone signs in again).", file=sys.stderr)
    return 0


__all__ = ["MAGIC", "EXTENSION", "DecryptError", "missing", "passphrase_problem", "derive",
           "secret_problem", "encrypt", "decrypt", "header_of", "recovery_id",
           "recovery_text", "parse_recovery", "key_names", "without_session_key", "main"]
