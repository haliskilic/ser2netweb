"""The configuration backups an archive destination receives: encrypted and authenticated,
never in clear; nothing on this node can decrypt them, and only the passphrase is needed to.

An admin sets a passphrase (Settings -> Traffic history -> Archive destinations). scrypt (a
random salt, N = 2^17, r = 8, p = 1, of the passphrase in Unicode NFC) turns it into a seed,
and HKDF-SHA256 the seed into two keys of their own: an X25519 private key and the
authentication key K_auth. ser2netweb keeps the **public key and K_auth** (config.json's
history.archive.backup_secret, with the salt and scrypt's parameters) and forgets the
passphrase, the seed and the private key. Each backup is encrypted to the public key as
`age` does — a new ephemeral X25519 key and its shared secret with the public key — but its
AES-256-GCM key is HKDF-SHA256 of the shared secret *and* K_auth, with the whole header in
HKDF's info and as the associated data. So:

  * decrypting needs the private key: only the passphrase gives it (config.json, a copy of
    the data folder, a downloaded backup can't decrypt one);
  * making a backup that decrypts needs K_auth: whoever reads the backups on a destination
    (each header shows the public key) can't forge one; config.json can, as the node itself
    can;
  * the passphrase alone decrypts (it gives both keys again): nothing else has to be kept
    for the day the node is lost. A new passphrase gives both keys anew.

The header also names the node (config.json's instance_id), when the backup was made and its
number (larger for each change of config.json the node backed up: at least the Unix time in
seconds, so it never starts again), all authenticated: an
older backup put under a newer name is told apart. A file is

    "S2NWBAK4" | kdf 1 (scrypt) | log2(N) | r | p | salt (16) | recipient public key (32)
    | K_auth id (8) | node (8) | made (ns, i64) | number (u64) | ephemeral public key (32)
    | nonce (12) | ciphertext | tag (16)

and decrypted with

    ser2netweb backup decrypt config-....json.enc [-o config.json] [--passphrase-file F]

which says which node made it, when and its number (and whether a newer one lies next to
it). The session key (secret_key) is left out of what is sent, as a downloaded backup leaves
it out. Without the passphrase nobody, not ser2netweb either, can read a backup: keep it
somewhere safe, apart from the backups.
"""
from __future__ import annotations

import argparse
import codecs
import datetime
import getpass
import hashlib
import json
import os
import re
import secrets
import stat
import struct
import sys
import tempfile
import unicodedata
from typing import IO, Any, Optional

MAGIC = b"S2NWBAK4"
KDF_SCRYPT = 1
LOG2_N, R, P = 17, 8, 1
# what a file may ask of decrypt (a changed header must not make it allocate or spin)
LOG2_N_RANGE = (10, 18)
SALT_LEN, KEY_LEN, NONCE_LEN, TAG_LEN, ID_LEN, NODE_LEN = 16, 32, 12, 16, 8, 8
HEADER = struct.Struct(">8sBBBB16s32s8s8sqQ32s12s")
INFO = b"ser2netweb configuration backup v4"
INFO_PRIVATE = b"ser2netweb backup x25519 v4"
INFO_AUTH = b"ser2netweb backup auth v4"
INFO_ID = b"ser2netweb backup auth id v4"
PASSPHRASE_MIN, PASSPHRASE_MAX = 10, 1024
BACKUP_MAX = 64 * 1024 * 1024       # a config.json is far smaller: larger is no backup
EXTENSION = "json.enc"
SECRET_VERSION = 4                  # backup_secret["v"]: the keys of this format's derivation


class DecryptError(ValueError):
    """Not a backup file of ser2netweb, the wrong passphrase, or a changed file."""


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


def _hkdf(ikm: bytes, info: bytes, salt: Optional[bytes] = None) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=KEY_LEN, salt=salt, info=info).derive(ikm)


def _keys(passphrase: str, salt: bytes, log2_n: int) -> tuple[Any, bytes]:
    """(the X25519 private key, K_auth) a passphrase gives: one scrypt, then HKDF with an
    info of each (neither key tells anything of the other)."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    text = unicodedata.normalize("NFC", passphrase)   # (a web form and a terminal agree)
    seed = Scrypt(salt=salt, length=KEY_LEN, n=1 << log2_n, r=R, p=P).derive(
        text.encode("utf-8"))
    return (X25519PrivateKey.from_private_bytes(_hkdf(seed, INFO_PRIVATE)),
            _hkdf(seed, INFO_AUTH))


def _raw_public(key: Any) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def auth_id(auth: bytes) -> bytes:
    """The 8 bytes a backup's header names its K_auth by (a quick "wrong passphrase")."""
    return hashlib.sha256(INFO_ID + auth).digest()[:ID_LEN]


def derive(passphrase: str, log2_n: Optional[int] = None,
           salt: Optional[bytes] = None) -> dict[str, Any]:
    """What config.json keeps of a passphrase (the backup_secret): {"v": 4, "kdf":
    "scrypt", "salt", "log2_n", "r", "p", "public", "auth"} (hex): the public key and K_auth,
    nothing that decrypts. Blocking: about a second of CPU and 128 MB. Needs
    cryptography."""
    log2_n = LOG2_N if log2_n is None else log2_n
    salt = salt if salt is not None else secrets.token_bytes(SALT_LEN)
    private, auth = _keys(passphrase, salt, log2_n)
    return {"v": SECRET_VERSION, "kdf": "scrypt", "salt": salt.hex(), "log2_n": log2_n,
            "r": R, "p": P, "public": _raw_public(private.public_key()).hex(),
            "auth": auth.hex()}


def _hex_of(value: Any, length: int) -> Optional[bytes]:
    try:
        raw = bytes.fromhex(value) if isinstance(value, str) else b""
    except ValueError:
        return None
    return raw if len(raw) == length else None


def secret_problem(secret: Any) -> Optional[str]:
    """Why a backup_secret can't be used (None when it can): only what this version's
    decrypt takes."""
    if not isinstance(secret, dict) or secret.get("kdf") != "scrypt":
        return "not a backup key"
    if "key" in secret:
        return "a key of an earlier draft that decrypts on its own: set the passphrase again"
    if secret.get("v") != SECRET_VERSION:   # (an earlier draft's keys: same names, other
        return "a key of an earlier draft: set the passphrase again"   # derivation)
    try:
        log2_n, r, p = int(secret["log2_n"]), int(secret["r"]), int(secret["p"])
    except (KeyError, TypeError, ValueError):
        return "not a backup key"
    if _hex_of(secret.get("salt"), SALT_LEN) is None or \
            _hex_of(secret.get("public"), KEY_LEN) is None or not (
            LOG2_N_RANGE[0] <= log2_n <= LOG2_N_RANGE[1]) or (r, p) != (R, P):
        return "not a backup key"
    if _hex_of(secret.get("auth"), KEY_LEN) is None:
        return "a key of an earlier draft: set the passphrase again"
    return None


def node_bytes(node: str) -> bytes:
    """A node's id as the header keeps it (config.json's instance_id: 16 hex digits)."""
    raw = _hex_of(node, NODE_LEN)
    return raw if raw is not None else hashlib.sha256(node.encode("utf-8")).digest()[:NODE_LEN]


def _aead_key(shared: bytes, auth: bytes, ephemeral: bytes, recipient: bytes,
              header: bytes) -> bytes:
    return _hkdf(shared + auth, INFO + header, salt=ephemeral + recipient)


def encrypt(data: bytes, secret: dict[str, Any], node: str = "", made_ns: int = 0,
            number: int = 0) -> bytes:
    """`data` encrypted to the backup_secret's public key and authenticated with its K_auth,
    the header naming `node`, when it was made (`made_ns`, default now) and its `number`
    (see the module docstring). Needs cryptography."""
    import time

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
                         auth_id(auth), node_bytes(node), made_ns or time.time_ns(),
                         max(0, number), eph_public, nonce)
    key = _aead_key(shared, auth, eph_public, recipient, header)
    return header + AESGCM(key).encrypt(nonce, data, header)


def header_of(blob: bytes) -> dict[str, Any]:
    """What a backup's header says (no passphrase needed; authenticated only once it is
    decrypted): {"log2_n", "r", "p", "salt", "public", "auth_id", "node", "made_ns",
    "number"}. Raises DecryptError when it is no backup of this version."""
    if blob[:len(MAGIC) - 1] != MAGIC[:-1]:
        raise DecryptError("not an encrypted ser2netweb configuration backup")
    if blob[:len(MAGIC)] != MAGIC:
        raise DecryptError("an encrypted backup of another format (an earlier or newer "
                           "ser2netweb)")
    if len(blob) < HEADER.size + TAG_LEN:
        raise DecryptError("the file is cut short (not a whole encrypted backup)")
    (_magic, kdf, log2_n, r, p, salt, recipient, aid, node, made_ns, number, _eph,
     _nonce) = HEADER.unpack(blob[:HEADER.size])
    if kdf != KDF_SCRYPT:
        raise DecryptError("an encrypted backup of an unknown kind (a newer ser2netweb?)")
    return {"log2_n": log2_n, "r": r, "p": p, "salt": salt.hex(), "public": recipient.hex(),
            "auth_id": aid.hex(), "node": node.hex(), "made_ns": made_ns, "number": number}


def decrypt(blob: bytes, passphrase: str) -> bytes:
    """A backup file decrypted with the passphrase alone (it gives the private key and
    K_auth again). Raises DecryptError. Needs cryptography."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(blob) > BACKUP_MAX:
        raise DecryptError("too large to be a configuration backup")
    head = header_of(blob)
    fields = HEADER.unpack(blob[:HEADER.size])
    salt, recipient, aid, eph_public, nonce = (fields[5], fields[6], fields[7], fields[11],
                                               fields[12])
    if not (LOG2_N_RANGE[0] <= head["log2_n"] <= LOG2_N_RANGE[1]) or \
            (head["r"], head["p"]) != (R, P):
        raise DecryptError("an encrypted backup with scrypt parameters this version does not "
                           "take (a newer ser2netweb, or a changed file)")
    try:
        private, auth = _keys(passphrase, salt, head["log2_n"])
    except (ValueError, MemoryError) as e:
        raise DecryptError(f"the key can't be derived: {e}") from None
    if _raw_public(private.public_key()) != recipient or auth_id(auth) != aid:
        raise DecryptError("wrong passphrase, or a changed file (the passphrase gives other "
                           "keys than the ones this backup names)")
    header = blob[:HEADER.size]
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(eph_public))
        key = _aead_key(shared, auth, eph_public, recipient, header)
        return AESGCM(key).decrypt(nonce, blob[HEADER.size:], header)
    except (InvalidTag, ValueError, OverflowError):
        raise DecryptError("the file was changed, or not made by a node of this passphrase "
                           "(its tag does not match)") from None


def made_text(head: dict[str, Any]) -> str:
    """"backup #n of node <id>, made <local time>" of a header."""
    try:
        when = datetime.datetime.fromtimestamp(head["made_ns"] / 1e9).astimezone().isoformat(
            timespec="seconds")
    except (OverflowError, ValueError, OSError):   # (a time no calendar has)
        when = f"at {head['made_ns']} ns"
    return f"backup #{head['number']} of node {head['node']}, made {when}"


def key_names(secret: dict[str, Any]) -> str:
    """The keys a backup is made with, as its .sha256 names them (no secret in it)."""
    return (f"public key {secret['public'][:16]}, authentication key id "
            f"{auth_id(bytes.fromhex(secret['auth'])).hex()}")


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
def _later(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Was backup `a` made after `b`? (its time, then its number)"""
    return (a["made_ns"], a["number"]) > (b["made_ns"], b["number"])


def _newer_next_to(path: str, head: dict[str, Any]) -> Optional[tuple[str, dict[str, Any]]]:
    """A backup of the same node made later, in the same folder (its header only: not
    authenticated until it is decrypted itself). Only plain files are looked at (no link, no
    FIFO or device: nothing that hangs or points elsewhere)."""
    folder = os.path.dirname(os.path.abspath(path))
    best: Optional[tuple[str, dict[str, Any]]] = None
    try:
        names = sorted(os.listdir(folder))
        mine = os.stat(path)
    except OSError:
        return None
    for name in names:
        if not name.endswith("." + EXTENSION):
            continue
        full = os.path.join(folder, name)
        try:
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) == (mine.st_dev,
                                                                        mine.st_ino):
                continue
            fd = os.open(full, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                         | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
            with os.fdopen(fd, "rb") as fh:
                other = header_of(fh.read(HEADER.size + TAG_LEN))
        except (OSError, DecryptError):
            continue
        if other["node"] == head["node"] and _later(other, head) and (
                best is None or _later(other, best[1])):
            best = (name, other)
    return best


def _write_private(out: str, data: bytes) -> None:
    """`data` into `out` as a new file of mode 0600 (what was there is replaced, not
    written into: its mode does not carry over)."""
    folder = os.path.dirname(os.path.abspath(out))
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".backup.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            if sys.platform != "win32":
                os.fchmod(fh.fileno(), 0o600)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


PASSPHRASE_FILE_MAX = 64 * 1024


def _first_line(fh: IO[bytes]) -> str:
    """The first line of a passphrase file, read by its byte order mark: Notepad may save
    UTF-8 with one, PowerShell 5.1's `>` writes UTF-16. Raises UnicodeDecodeError."""
    data = fh.readline(PASSPHRASE_FILE_MAX)
    utf16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    if utf16:   # (a line's end is two bytes there)
        data += fh.read(PASSPHRASE_FILE_MAX)
        data = data[:len(data) & ~1]
    text = data.decode("utf-16" if utf16 else "utf-8-sig")
    return re.split(r"\r\n|\r|\n", text, maxsplit=1)[0]


def main(argv: list[str]) -> int:
    """`ser2netweb backup decrypt FILE [-o OUT] [--passphrase-file F] [--force]`: 0 done, 1
    wrong passphrase / not a backup / a changed file, 2 usage, a file that can't be read or
    written, or cryptography missing."""
    ap = argparse.ArgumentParser(
        prog="ser2netweb backup",
        description="Configuration backups an archive destination received (encrypted).")
    sub = ap.add_subparsers(dest="command", required=True)
    dec = sub.add_parser("decrypt", help="decrypt a backup with the backup passphrase",
                         description="Decrypt a configuration backup (.json.enc) that "
                         "ser2netweb sent to an archive destination: the backup passphrase "
                         "is all it needs.")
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
    try:
        if args.passphrase_file == "-":  # noqa: S105 - a file name, not a password
            passphrase = sys.stdin.readline().rstrip("\r\n")
        elif args.passphrase_file:
            with open(args.passphrase_file, "rb") as fh:
                passphrase = _first_line(fh)
        else:
            passphrase = getpass.getpass("Backup passphrase: ")
    except UnicodeDecodeError:
        print(f"ser2netweb backup: {args.passphrase_file}: the passphrase file is not text "
              "(UTF-8)", file=sys.stderr)
        return 2
    except (OSError, EOFError, KeyboardInterrupt) as e:
        print(f"ser2netweb backup: no passphrase: {e}", file=sys.stderr)
        return 2
    try:
        data = decrypt(blob, passphrase)
    except DecryptError as e:
        print(f"ser2netweb backup: {args.file}: {e}", file=sys.stderr)
        return 1
    said = f"{made_text(head)} (authenticated: made with this passphrase's keys)"
    newer = _newer_next_to(args.file, head)
    if newer is not None:
        said += (f"; NOTE: {newer[0]} next to it says it is {made_text(newer[1])}: a later "
                 "one of the same node")
    if out == "-":
        sys.stdout.buffer.write(data)
        sys.stdout.flush()
        print(f"ser2netweb backup: {said}", file=sys.stderr)
        return 0
    try:
        _write_private(out, data)   # (secrets inside)
    except OSError as e:
        print(f"ser2netweb backup: {out}: {e.strerror or e}", file=sys.stderr)
        return 2
    print(f"{out}: the configuration ({len(data)} bytes), {said}. To use it, put it in place "
          "of config.json while ser2netweb is stopped (it has no session key: a new one is "
          "made at the start, and everyone signs in again).", file=sys.stderr)
    return 0


__all__ = ["MAGIC", "EXTENSION", "DecryptError", "missing", "passphrase_problem", "derive",
           "secret_problem", "encrypt", "decrypt", "header_of", "auth_id", "made_text",
           "key_names", "node_bytes", "without_session_key", "main"]
