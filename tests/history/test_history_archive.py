"""The archive destinations of the traffic history (ser2netweb/history/archive/): the file
name template, the encrypted configuration backups, AWS Signature Version 4, and the
manager's uploads to a folder destination in this process (tests/_asgi.py, the history's
stores running).

Checked:
  * template: every field, unsafe characters and names made safe, "/" folders, {date:FMT},
    local time vs UTC (a time zone given, and TZ on POSIX), refusals, -n on a collision;
  * crypto: AES-256-GCM with a scrypt key round trip, a wrong passphrase or a changed file
    refused, `ser2netweb backup decrypt` (0600, exit codes);
  * SigV4: AWS's published examples (the signing key, get-vanilla, S3 GET and PUT Object);
  * plan / watermark: the next file's records (no gap, no overlap), FILE_SOURCE_MAX
    chunks, raw segments once closed, records dropped before they were sent; unsent bytes,
    at risk, the schedules' next times, the back-off;
  * a folder destination end to end: the file under its template name, a .sha256 next to
    it that `sha256sum -c` takes, with the records, times and the line's chain head; no
    temporary file left; a taken name gets "-2"; the watermark goes on across a restart of
    the manager, the files together hold every record once;
  * half of a line's size not sent yet starts a round whatever the schedule; a line about
    to drop what a destination has not got sends archive_behind; records dropped before
    they were sent are said in the next file (text and .sha256), counted, and written to the
    line's history as a GAP record;
  * a failing destination: its status, the back-off, archive_failing from the third failure
    in a row, the watermark unchanged; Upload now skips the back-off;
  * the configuration backup: only with the passphrase, encrypted, sent again only when
    config.json changed, decrypted to config.json's bytes.

Run: python3 tests/history/test_history_archive.py
"""
import asyncio
import datetime
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._optional import need

from ser2netweb.config import ConfigError
from ser2netweb.history.archive import crypto, manager as am, sigv4, template
from ser2netweb.history.archive.protocols import (Destination, FolderDestination, NameTaken,
                                                  UploadError, allowed_name, temp_name)

MID, BID = "a00000000001", "b00000000001"
ABS_X = os.path.abspath(os.sep + "x")   # (a full path of this system: D:\\x on Windows)


def _symlink(target, link):
    """Make a symbolic link; False where this account may not (Windows without the
    privilege): that part of a test is skipped."""
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError, AttributeError):
        return False
    return True
MKEY, BKEY = f"m-{MID}", f"c-{BID}"


# ---------------------------------------------------------------------------- template
def test_template():
    utc = datetime.timezone.utc
    plus3 = datetime.timezone(datetime.timedelta(hours=3))
    start = int(datetime.datetime(2026, 12, 13, 22, 58, 7, tzinfo=utc).timestamp()) * 10**9
    end = start + 3600 * 10**9 + 5 * 10**9
    values = {"node": "plc node", "host": "box-1", "line": "Line 1/A", "line_id": MID,
              "port": "/dev/ttyUSB0", "tcp": 4001, "kind": "mapping", "seq": 42, "ext": "log.gz"}
    path = template.render(template.DEFAULT, values, start, end, tz=utc)
    assert path == ("plc_node/Line_1_A/2026-12-13/Line_1_A_ttyUSB0_20261213-225807_"
                    "20261213-235812.log.gz"), path
    path = template.render(template.DEFAULT, values, start, end, tz=plus3)
    assert path.split("/")[2] == "2026-12-14" and "20261214-015807_20261214-025812" in path, path
    p = template.render("{date:%Y/%m}/{utc_date}T{utc_time}_{time}_{host}_{kind}_{tcp}_{seq}"
                        "_{line_id}.{ext}", values, start, end, tz=plus3)
    assert p == f"2026/12/2026-12-13T225807_015807_box-1_mapping_4001_000042_{MID}.log.gz", p
    # unsafe characters, dot-only parts, reserved names, empty parts
    bad = {**values, "line": '../a:b*c?"<>|', "node": "CON", "port": "COM3"}
    p = template.render("/{node}//{line}/../x y/{port}.{ext}", bad, start, tz=utc)
    assert p == "_CON/.._a_b_c_____/__/x_y/_COM3.log.gz", p
    assert all(part not in ("..", ".") for part in p.split("/"))
    assert template.safe_part("Ölçüm-ç.log") == "Ölçüm-ç.log", "letters of every language stay"
    assert template.safe_part("...") == "___" and template.safe_part("lpt1.txt") == "_lpt1.txt"
    # refusals
    for tmpl, word in (("{nope}.log", "not a field"), ("{line", "brace"),
                       ("{time:%H}.log", "Only {date}"), ("{line!r}", "not a field"),
                       ("a/", "end with a file name"), ("", "empty"), ("a\x01b", "control")):
        problem = template.problem(tmpl)
        assert problem and word in problem, (tmpl, problem)
    assert template.problem(template.DEFAULT) is None
    assert template.problem(template.BACKUP_DEFAULT, template.BACKUP_FIELDS) is None
    assert template.problem("{line}.x", template.BACKUP_FIELDS), "a backup has no line"
    assert template.changes(template.DEFAULT) and not template.changes("{node}/{line}.{ext}")
    assert template.changes("{date:%H%M}.log")
    # collisions: -n before the extension
    assert template.with_suffix("a/b.log.gz", 2, "log.gz") == "a/b-2.log.gz"
    assert template.with_suffix("a/b.csv", 3) == "a/b-3.csv"
    assert template.with_suffix("noext", 2) == "noext-2"
    assert template.preview("{x}", values, start, end)["error"]
    # local time by default: TZ on POSIX
    if hasattr(__import__("time"), "tzset"):
        import time
        old = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "Asia/Tokyo"   # (+09:00, no summer time)
            time.tzset()
            local = template.render("{date}_{time}_{utc_time}", values, start)
            assert local == "2026-12-14_075807_225807.log.gz", local
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
    # the format's extension, always (a template can't name a .bat or an .exe)
    assert template.render("update.bat", {**values, "ext": "csv"}, start) == "update.bat.csv"
    assert template.render("x/{line}.{ext}", {**values, "ext": "csv"}, start) == "x/Line_1_A.csv"
    # lengths in UTF-8 bytes: a long name in letters of 3 bytes each still fits, the start,
    # the times and the extension stay
    long_cjk = {**values, "line": "測" * 70, "node": "節" * 90}
    p = template.render(template.DEFAULT, long_cjk, start, end, tz=utc)
    parts = p.split("/")
    assert all(len(x.encode()) <= template.PART_MAX for x in parts), [len(x.encode()) for x in parts]
    assert len(parts[-1].encode()) <= template.NAME_MAX and parts[-1].endswith(
        "_20261213-225807_20261213-235812.log.gz"), parts[-1]
    assert len(parts[1].encode()) <= template.FIELD_MAX, "a field's text is cut first"
    long_ascii = template.render("{line}_" + "x" * 300 + "_{start}.{ext}", values, start, tz=utc)
    assert long_ascii.endswith("_20261213-225807.log.gz") and "~" in long_ascii, long_ascii
    assert len(long_ascii.encode()) <= template.NAME_MAX
    print("template: fields, safe names, folders, time zones, refusals, -n, the extension "
          "always, lengths in bytes  OK")


# ---------------------------------------------------------------------------- crypto
def test_crypto():
    if not need("cryptography", what="encrypted configuration backups"):
        return
    secret = crypto.derive("correct horse battery", log2_n=10)
    assert crypto.secret_problem(secret) is None
    assert set(secret) == {"v", "kdf", "salt", "log2_n", "r", "p", "public", "auth"}, \
        "the public key and the authentication key, nothing that decrypts"
    data = json.dumps({"users": [], "x": "y" * 40}).encode()
    blob = crypto.encrypt(data, secret, "4157000000000002", 1_797_000_000 * 10**9, 7)
    assert blob.startswith(b"S2NWBAK4") and data not in blob
    assert crypto.encrypt(data, secret) != blob, "a new ephemeral key each time"
    # T1: the passphrase alone decrypts (both keys come from it again)
    assert crypto.decrypt(blob, "correct horse battery") == data
    h = crypto.header_of(blob)
    assert (h["node"], h["made_ns"], h["number"]) == ("4157000000000002",
                                                       1_797_000_000 * 10**9, 7), h
    assert "backup #7 of node 4157000000000002" in crypto.made_text(h)
    # the same passphrase (and salt) gives the same keys; a new passphrase new ones (T6)
    same = crypto.derive("correct horse battery", log2_n=10, salt=bytes.fromhex(secret["salt"]))
    assert same == secret
    other = crypto.derive("another passphrase!", log2_n=10)
    assert other["auth"] != secret["auth"] and other["public"] != secret["public"]
    # what config.json keeps decrypts nothing: none of its values is the key
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    head = crypto.HEADER.size
    for value in secret.values():
        if isinstance(value, str) and len(value) == 64:
            try:
                AESGCM(bytes.fromhex(value)).decrypt(blob[head - 12:head], blob[head:],
                                                     blob[:head])
            except InvalidTag:
                continue
            raise AssertionError("config.json's backup_secret decrypted a backup")
    # N1: whoever reads the backups (every header shows the public key) can't make one: a
    # backup made with the right public key but another authentication key is refused
    forged_secret = {"v": 4, "kdf": "scrypt", "salt": h["salt"], "log2_n": h["log2_n"],
                     "r": h["r"],
                     "p": h["p"], "public": h["public"], "auth": "11" * 32}
    forged = crypto.encrypt(b'{"users": [{"username": "evil"}]}', forged_secret)
    # ... and with the header's authentication key id copied in too (the tag says no)
    aid = 8 + 4 + 16 + 32
    forged_id = forged[:aid] + blob[aid:aid + 8] + forged[aid + 8:]
    for bad, word in ((forged, "wrong passphrase"), (forged_id, "tag")):
        try:
            crypto.decrypt(bad, "correct horse battery")
        except crypto.DecryptError as e:
            assert word in str(e), (word, e)
        else:
            raise AssertionError("a backup made without the authentication key decrypted")
    # T12: the node, the time and the number are authenticated: a changed one is refused
    for off in (aid + 8, aid + 16, aid + 24):
        try:
            crypto.decrypt(blob[:off] + bytes([blob[off] ^ 1]) + blob[off + 1:],
                           "correct horse battery")
        except crypto.DecryptError:
            pass
        else:
            raise AssertionError(f"a changed header byte {off} decrypted")
    # an earlier draft's keys, parameters decrypt does not take: refused before any backup
    assert crypto.secret_problem({**secret, "key": "00" * 32})
    assert crypto.secret_problem({k: v for k, v in secret.items() if k != "auth"})
    for k, v in (("r", 16), ("p", 2), ("log2_n", 30), ("log2_n", 9), ("auth", "zz")):
        assert crypto.secret_problem({**secret, k: v}), (k, v)
    # N16: the passphrase as typed in either Unicode form (a web form, a terminal)
    import unicodedata
    nfc = unicodedata.normalize("NFC", "Şifre-çok-gizli-ğüş")
    b2 = crypto.encrypt(b"{}", crypto.derive(nfc, log2_n=10))
    assert crypto.decrypt(b2, unicodedata.normalize("NFD", nfc)) == b"{}"
    for bad_pass, bad_blob, word in (
            ("wrong passphrase!", blob, "wrong passphrase"),
            ("correct horse battery", blob[:-1] + bytes([blob[-1] ^ 1]), "changed"),
            ("correct horse battery", blob[:60] + bytes([blob[60] ^ 1]) + blob[61:], ""),
            ("correct horse battery", b"not a backup", "not an"),
            ("correct horse battery", b"S2NWBAK3" + bytes(200), "another format"),
            ("correct horse battery", blob[:head + 3], "cut short"),
            ("correct horse battery", blob[:3], "not an"),
            # a header that asks for memory or time this version never uses (L1)
            ("correct horse battery", blob[:9] + bytes([30]) + blob[10:], "parameters"),
            ("correct horse battery", blob[:10] + bytes([0]) + blob[11:], "parameters"),
            ("correct horse battery", blob[:11] + bytes([255]) + blob[12:], "parameters"),
            # a changed salt: said as a wrong passphrase or a changed file (T16)
            ("correct horse battery", blob[:12] + bytes([blob[12] ^ 1]) + blob[13:],
             "or a changed file"),
            # an all-zero ephemeral key (a low-order point)
            ("correct horse battery", blob[:head - 44] + bytes(32) + blob[head - 12:], "")):
        try:
            crypto.decrypt(bad_blob, bad_pass)
        except crypto.DecryptError as e:
            assert word in str(e), (word, e)
        else:
            raise AssertionError("decrypted")
    assert crypto.passphrase_problem("short") and crypto.passphrase_problem(None)
    assert crypto.passphrase_problem("long enough passphrase") is None
    stripped = crypto.without_session_key(json.dumps({"secret_key": "s" * 64, "a": 1}).encode())
    assert b"secret_key" not in stripped and json.loads(stripped) == {"a": 1}
    with tempfile.TemporaryDirectory() as tmp:
        enc = os.path.join(tmp, "config-x.json.enc")
        with open(enc, "wb") as fh:
            fh.write(blob)
        pw = os.path.join(tmp, "pw")
        with open(pw, "w") as fh:
            fh.write("correct horse battery\n")
        assert crypto.main(["decrypt", enc, "--passphrase-file", pw]) == 0
        out = os.path.join(tmp, "config-x.json")
        with open(out, "rb") as fh:
            assert fh.read() == data
        if os.name == "posix":
            assert os.stat(out).st_mode & 0o777 == 0o600, oct(os.stat(out).st_mode)
        assert crypto.main(["decrypt", enc, "--passphrase-file", pw]) == 2, "exists: no -f"
        if os.name == "posix":   # (N16: --force replaces it: a 0644 file becomes 0600)
            os.chmod(out, 0o644)
        assert crypto.main(["decrypt", enc, "--passphrase-file", pw, "--force"]) == 0
        if os.name == "posix":
            assert os.stat(out).st_mode & 0o777 == 0o600, oct(os.stat(out).st_mode)
        with open(pw, "w") as fh:
            fh.write("not the passphrase\n")
        assert crypto.main(["decrypt", enc, "--passphrase-file", pw, "--force"]) == 1
        assert crypto.main(["decrypt", os.path.join(tmp, "none")]) == 2
        tampered = os.path.join(tmp, "t.json.enc")
        with open(tampered, "wb") as fh:
            fh.write(blob[:9] + bytes([30]) + blob[10:])
        assert crypto.main(["decrypt", tampered, "--passphrase-file", pw, "-o", "-"]) == 1
        os.remove(tampered)
        # the command line, as a user runs it: it says which backup it is, and that a newer
        # one of the same node lies next to it (an old one put under a new name, T12)
        with open(pw, "w") as fh:
            fh.write("correct horse battery\n")
        with open(os.path.join(tmp, "config-y.json.enc"), "wb") as fh:
            fh.write(crypto.encrypt(data, secret, "4157000000000002", 0, 9))
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
        r = subprocess.run([sys.executable, os.path.join(root, "ser2netweb.py"), "backup",
                            "decrypt", enc, "-o", "-", "--passphrase-file", pw],
                           capture_output=True, timeout=120)
        assert r.returncode == 0 and r.stdout == data, (r.returncode, r.stderr[-500:])
        said = r.stderr.decode()
        assert "backup #7 of node 4157000000000002" in said and \
            "made with this passphrase's keys" in said, said
        assert "config-y.json.enc" in said and "#9" in said, said
        # L3: a dangling link, a FIFO and a folder named like a backup next to it: looked
        # past (no traceback, no hang)
        _symlink(os.path.join(tmp, "gone.json.enc"), os.path.join(tmp, "a.json.enc"))
        if hasattr(os, "mkfifo"):
            os.mkfifo(os.path.join(tmp, "b.json.enc"))
        os.mkdir(os.path.join(tmp, "c.json.enc"))
        r = subprocess.run([sys.executable, os.path.join(root, "ser2netweb.py"), "backup",
                            "decrypt", enc, "-o", "-", "--passphrase-file", pw],
                           capture_output=True, timeout=60)
        assert r.returncode == 0 and r.stdout == data, (r.returncode, r.stderr[-500:])
        # N3: a time no calendar has is said as a number, not a traceback
        assert "ns" in crypto.made_text({**h, "made_ns": 10**30})
    print("crypto: X25519 to a key the passphrase gives, sealed with an authentication key it "
          "gives too (HKDF over the shared secret and it, the header as AAD): the passphrase "
          "alone decrypts, a backup made from a header alone is refused; node, time and "
          "number authenticated; NFC; refusals; ser2netweb backup decrypt  OK")


# ---------------------------------------------------------------------------- SigV4
def test_sigv4():
    # https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv-create-signed-request.html
    # (the signing key example) and the aws-sig-v4-test-suite (get-vanilla)
    key = sigv4.signing_key("wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "20120215",
                            "us-east-1", "iam")
    assert key.hex() == "f4780e2d9f65fa895f9c67b32ce1baf0b0d8a43505a000a1a9e090d414db404d"
    auth = sigv4.authorization("GET", "/", {}, {"Host": "example.amazonaws.com",
                                                "X-Amz-Date": "20150830T123600Z"},
                               sigv4.EMPTY_SHA256, "AKIDEXAMPLE",
                               "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "us-east-1",
                               "service", "20150830T123600Z")
    assert auth.endswith("SignedHeaders=host;x-amz-date, Signature=5fa00fa31553b73ebf1942676e"
                         "86291e8372ff2a2260956d9b8aae1d763fbf31"), auth
    # the S3 examples (Signature Version 4, a payload in a single chunk)
    secret = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    get = sigv4.authorization("GET", "/test.txt", {}, {
        "Host": "examplebucket.s3.amazonaws.com", "Range": "bytes=0-9",
        "x-amz-content-sha256": sigv4.EMPTY_SHA256, "x-amz-date": "20130524T000000Z"},
        sigv4.EMPTY_SHA256, "AKIAIOSFODNN7EXAMPLE", secret, "us-east-1", "s3",
        "20130524T000000Z")
    assert get.endswith("Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036"
                        "bdb41"), get
    body = b"Welcome to Amazon S3."
    ph = hashlib.sha256(body).hexdigest()
    put = sigv4.sign("PUT", sigv4.uri_encode("/test$file.text"), {}, {
        "Host": "examplebucket.s3.amazonaws.com", "Date": "Fri, 24 May 2013 00:00:00 GMT",
        "x-amz-storage-class": "REDUCED_REDUNDANCY"}, ph, "AKIAIOSFODNN7EXAMPLE", secret,
        "us-east-1", "s3", "20130524T000000Z")
    assert put["Authorization"].endswith("Signature=98ad721746da40c64f1a55b78f14c238d841ea1380"
                                         "cd77a1b5971af0ece108bd"), put
    assert put["x-amz-content-sha256"] == ph
    assert sigv4.uri_encode("/a b/ç~.txt") == "/a%20b/%C3%A7~.txt"
    print("SigV4: AWS's published examples  OK")


# ---------------------------------------------------------------------------- plan
class _Ref:
    def __init__(self, first, last, t):
        self.first_no, self.last_no, self.min_ts, self.max_ts = first, last, t, t + 1


class _Seg:
    def __init__(self, seq, first, last, size, closed=True):
        self.seq, self.size, self.closed = seq, size, closed
        self.blocks = [_Ref(first, last, seq * 1000)]


def test_plan_and_schedule():
    segs = [_Seg(3, 101, 200, 1000), _Seg(4, 201, 300, 1000), _Seg(5, 301, 350, 400, False)]
    p = am.plan(segs, None, False)
    assert (p.after, p.upto, p.missed, p.more) == (100, 350, None, False), p
    p = am.plan(segs, {"no": 250}, False)
    assert (p.after, p.upto, p.missed) == (250, 350, None), p
    assert am.plan(segs, {"no": 350}, False) is None
    p = am.plan(segs, {"no": 40}, False)
    assert p.missed == (41, 100) and p.after == 100 and p.upto == 350, p
    p = am.plan(segs, {"no": 100}, False, limit=1500)
    assert (p.upto, p.more) == (300, True), p   # (two segments reach the limit)
    p = am.plan(segs, {"no": 100}, True)
    assert (p.seqs, p.upto, p.more) == ((3, 4), 300, False), "raw: closed segments only"
    p = am.plan(segs, {"no": 100}, True, limit=1000)
    assert (p.seqs, p.more) == ((3, 3), True), p
    assert am.plan(segs, {"no": 300}, True) is None, "the open segment waits until it closes"
    assert am.unsent_bytes(segs, 250) == 500 + 400 and am.unsent_bytes(segs, 350) == 0
    assert am.unsent_bytes(segs, 100) == 2400
    assert am.at_risk(segs, 150, 3000) and not am.at_risk(segs, 200, 3000)
    assert not am.at_risk(segs, 150, 10**6) and am.at_risk(segs, None, 4000)
    # the schedules
    t = datetime.datetime(2026, 12, 13, 10, 30, tzinfo=datetime.timezone.utc).timestamp()
    assert am.next_due("hourly", t) == t + 1800
    assert am.next_due("hourly", t, 60) == t + 1860
    assert am.next_due("hourly", t + 1800, 0) == t + 1800 + 3600, "at the hour: the next one"
    assert am.next_due("segment", t) is None
    daily = am.next_due("daily", t, 30)
    local = datetime.datetime.fromtimestamp(daily - 30).astimezone()
    assert (local.hour, local.minute, local.second) == (0, 0, 0) and 0 < daily - t <= 86400 + 30
    assert [am.backoff(n) for n in range(1, 10)] == [30, 60, 120, 300, 600, 1200, 1800, 1800,
                                                     1800]
    # a history that began again: another identity, or a watermark above the newest record
    assert not am.restarted({"no": 300, "gen": 5}, 5, segs)
    assert am.restarted({"no": 300, "gen": 5}, 6, segs)
    assert am.restarted({"no": 999, "gen": 5}, 5, segs)
    assert not am.restarted({"gen": 5}, 6, segs) and not am.restarted(None, 6, segs)
    p = am.plan(segs, {"gen": 6, "seq": 4}, False)
    assert (p.after, p.upto, p.missed) == (100, 350, None), "a mark without a number: all"
    print("plan: no gap, no overlap, chunks, raw segments, missed; unsent, at risk; schedules, "
          "back-off  OK")


# ---------------------------------------------------------------------------- destinations
class _Recorder(Destination):
    """A destination that notes what it is asked (exists / put) in memory."""

    def __init__(self, renames=True):
        super().__init__(types.SimpleNamespace(protocol="test"))
        self.files, self.calls = {}, []
        self.renames = renames

    async def connect(self):
        pass

    async def exists(self, path):
        return path in self.files

    async def put(self, src, path):
        data = src if isinstance(src, bytes) else open(src, "rb").read()
        self.calls.append(("put", path))
        self.files[path] = data


def test_temp_and_rename():
    async def run(tmp):
        dest = types.SimpleNamespace(protocol="folder", folder=os.path.join(tmp, "out"),
                                     id="00000000000000aa")
        d = FolderDestination(dest, salt="node-1")
        await d.connect()
        src = os.path.join(tmp, "src")
        with open(src, "wb") as fh:
            fh.write(b"hello")
        seen = []
        real_link, real_rename = os.link if hasattr(os, "link") else None, os.rename

        def spy(a, b):
            seen.append((os.path.basename(a), os.path.basename(b)))
            return (real_link if name == "link" else real_rename)(a, b)

        name = "link" if sys.platform != "win32" else "rename"
        setattr(os, name, spy)
        try:
            await d.put(src, "file.log")   # (no folder in the name: the base is made too)
            await d.put(src, "x/y/file.log")
        finally:
            setattr(os, name, real_link if name == "link" else real_rename)
        token = d.token("x/y/file.log")
        assert len(token) == 8 and token != d.token("file.log"), "a token per file"
        assert token != FolderDestination(dest, salt="node-2").token("x/y/file.log"), \
            "two nodes never share a temporary name"
        assert seen[-1] == (f".file.log.{token}.part", "file.log"), seen
        out = os.path.join(tmp, "out", "x", "y", "file.log")
        assert open(out, "rb").read() == b"hello"
        assert not [n for n in os.listdir(os.path.dirname(out)) if n.endswith(".part")]
        if os.name == "posix":
            assert os.stat(out).st_mode & 0o777 == 0o640, oct(os.stat(out).st_mode)
        assert await d.exists("x/y/file.log") and not await d.exists("x/y/other.log")
        assert await d.size("x/y/file.log") == 5
        try:
            await d.put(b"other", "x/y/file.log")
        except NameTaken:
            pass
        else:
            raise AssertionError("written over")
        assert open(out, "rb").read() == b"hello"
        # only the archive's extensions, never outside the folder (M4)
        for bad in ("update.bat", "x/run.exe", "a.log.bat", ".log"):
            try:
                await d.put(b"x", bad)
            except UploadError as e:
                assert "not a file name of the archive" in str(e), e
            else:
                raise AssertionError(bad)
        for good in ("a.csv.gz", "b.jsonl.sha256", "c.json.enc", "d.zip"):
            assert allowed_name(good), good
        outside = os.path.join(tmp, "outside")
        os.makedirs(outside)
        if _symlink(outside, os.path.join(tmp, "out", "escape")):
            try:
                await d.put(b"x", "escape/a.log")
            except UploadError as e:
                assert "outside" in str(e), e
            else:
                raise AssertionError("written through a link out of the folder")
            assert os.listdir(outside) == []
        assert temp_name("a/b.log", "t1") == "a/.b.log.t1.part" and temp_name("b") == ".b.part"
        assert "folder" in await FolderDestination(dest).check()

    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(run(tmp))
    print("put: a temporary name per file and node, renamed without replacing (NameTaken), "
          "0640, only archive extensions, never outside the folder  OK")


# ---------------------------------------------------------------------------- the manager
def config(**more):
    return {"instance_id": "4157000000000002",
            "admin_ui": {"node_name": "node-a"},
            "mappings": [{"id": MID, "name": "PLC 1", "enabled": False,
                          "serial": {"port": "/dev/ttyS-arch"}, "network": {"port": 47201}}],  # fixed port: never started (disabled)
            "can_buses": [{"id": BID, "name": "bench", "enabled": False,
                           "adapter": {"backend": "sim", "channel": "arch0"}}],
            **more}


def _start(a):
    a.loop.run_until_complete(a.state.history.start())


def _stop(a):
    a.loop.run_until_complete(a.state.archive.close())
    a.loop.run_until_complete(a.state.history.close())


def _traffic(a, key, n, size=24, seed=1):
    line = a.state.history.line(key)
    rng = random.Random(seed)
    sid = line.open_session("raw", "10.0.0.5:5000", "ali", "operator")
    for i in range(n):
        if i % 2:
            line.to_device(sid, b"cmd%05d " % i + rng.randbytes(size))
        else:
            line.from_device(b"rep%05d " % i + rng.randbytes(size))
    line.close_session(sid, "client-closed")
    st = a.state.history.store(key)
    st.flush().result(timeout=60)


def _numbers(folder):
    """The record numbers in every jsonl file under `folder` (and the files)."""
    nos, files = [], []
    for dirpath, _dirs, names in os.walk(folder):
        for n in sorted(names):
            if n.endswith(".jsonl"):
                files.append(os.path.join(dirpath, n))
                with open(os.path.join(dirpath, n), encoding="utf-8") as fh:
                    nos += [json.loads(x)["no"] for x in fh if x.strip()]
    return nos, files


def _all_numbers(a, key, upto=None):
    reader = a.state.history.reader(key)
    return [ev.no for ev in reader.iter_events() if upto is None or ev.no <= upto]


def _add(a, **fields):
    data = {"name": "nas", "protocol": "folder", "folder": os.path.join(a.tmp, "archive"),
            "format": "jsonl", "gzip": False, "schedule": "hourly", **fields}
    return a.loop.run_until_complete(a.state.archive.save_destination(data, user="admin"))


def test_folder_round_and_restart():
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 50)
        dest = _add(a, lines=[MKEY])
        assert a.loop.run_until_complete(a.state.archive.round(dest.id)) is True
        out = os.path.join(a.tmp, "archive")
        nos, files = _numbers(out)
        assert len(files) == 1, files
        first = files[0]
        rel = os.path.relpath(first, out).replace(os.sep, "/")
        parts = rel.split("/")
        assert parts[0] == "node-a" and parts[1] == "PLC_1" and parts[3].startswith(
            "PLC_1_ttyS-arch_") and parts[3].endswith(".jsonl"), rel
        assert nos == _all_numbers(a, MKEY), "the first file: every record kept"
        # the .sha256 next to it
        with open(first + ".sha256", encoding="utf-8") as fh:
            side = fh.read().splitlines()
        digest = hashlib.sha256(open(first, "rb").read()).hexdigest()
        assert side[0] == f"{digest}  {os.path.basename(first)}", side
        assert any(x.startswith(f"# chain head: {MKEY} seq=") and "chain=" in x for x in side), side
        assert any(x.startswith(f"# records {nos[0]}-") for x in side) or any(
            x.startswith("# records ") for x in side), side
        if shutil.which("sha256sum"):
            r = subprocess.run(["sha256sum", "-c", os.path.basename(first) + ".sha256"],
                               cwd=os.path.dirname(first), capture_output=True, text=True)
            assert r.returncode == 0 and ": OK" in r.stdout, (r.stdout, r.stderr)
        leftovers = [n for _d, _s, names in os.walk(out) for n in names if n.endswith(".part")]
        assert not leftovers, leftovers
        st = a.state.archive.status(dest.id)
        assert st["state"] == "ok" and st["files"] == 1 and st["lines"][MKEY]["seq"] == 1, st
        assert not os.listdir(a.state.archive.tmp), "no temporary file left"
        # the History overview's "Last archive": when a file of the line last went
        sent = a.state.archive.last_upload(MKEY)
        assert isinstance(sent, float) and abs(sent - time.time()) < 120, sent
        assert a.state.archive.last_upload(BKEY) is None, "a line not sent: none"
        # more traffic, then a restart of the manager: it goes on where it was
        _traffic(a, MKEY, 30, seed=2)
        a.loop.run_until_complete(a.state.archive.close())
        with open(a.state.archive.path, encoding="utf-8") as fh:
            saved = json.load(fh)
        assert saved["destinations"][dest.id]["lines"][MKEY]["no"] == nos[-1] or \
            saved["destinations"][dest.id]["lines"][MKEY]["no"] >= nos[-1], saved
        if os.name == "posix":
            assert os.stat(a.state.archive.path).st_mode & 0o077 == 0, "private"
        fresh = am.ArchiveManager(a.state)
        a.state.archive = fresh
        a.loop.run_until_complete(fresh.start())
        # a file of that name is there already: -2 (the new file's name differs anyway: the
        # times; so take the name it will get and put something there first)
        assert a.loop.run_until_complete(fresh.round(dest.id)) is True
        nos2, files2 = _numbers(out)
        assert len(files2) == 2, files2
        assert sorted(nos2) == _all_numbers(a, MKEY) and len(set(nos2)) == len(nos2), \
            "no gap, no overlap across the restart"
        assert fresh.status(dest.id)["lines"][MKEY]["seq"] == 2
        sent2 = fresh.last_upload(MKEY)
        assert sent2 is not None and sent2 >= sent, (sent, sent2)
        # nothing new: nothing sent (and the last archive stays)
        assert a.loop.run_until_complete(fresh.round(dest.id)) is True
        assert len(_numbers(out)[1]) == 2
        assert fresh.last_upload(MKEY) == sent2
        # a taken name: -2
        conn = _Recorder()
        conn.files["a/b.log"] = b"x"
        conn.files["a/b-2.log.sha256"] = b"x"
        assert a.loop.run_until_complete(fresh._free(conn, "a/b.log", "log")) == "a/b-3.log"
        _stop(a)
    print("folder destination: template name, .sha256 with the chain head, no temporary "
          "file; the watermark goes on across a restart (no gap, no overlap)  OK")


def test_formats_and_can():
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 20)
        line = a.state.history.line(BKEY)
        line.event("bus-state", state="error-active")
        st = a.state.history.store(BKEY)
        st.flush().result(timeout=60)
        dest = _add(a, format="text", can_format="candump", gzip=True,
                    template="{kind}/{line}_{seq}.{ext}")
        assert a.loop.run_until_complete(a.state.archive.round(dest.id))
        out = os.path.join(a.tmp, "archive")
        names = sorted(os.path.relpath(os.path.join(d, n), out).replace(os.sep, "/")
                       for d, _s, ns in os.walk(out) for n in ns)
        assert names == ["can/bench_000001.log.gz", "can/bench_000001.log.gz.sha256",
                         "mapping/PLC_1_000001.log.gz", "mapping/PLC_1_000001.log.gz.sha256"], names
        import gzip
        text = gzip.decompress(open(os.path.join(out, "mapping/PLC_1_000001.log.gz"), "rb")
                               .read()).decode()
        assert "ser2netweb traffic history: PLC 1" in text and "net>ser" in text, text[:300]
        side = open(os.path.join(out, "mapping/PLC_1_000001.log.gz.sha256")).read()
        assert ", format text, gzip" in side
        _stop(a)
    print("formats: text gzipped for a mapping, candump for a CAN bus, one file each  OK")


def test_raw_format():
    with App(config(history={"default_mb": 100, "lines": {MKEY: {"mb": 1}}})) as a:
        _start(a)
        _traffic(a, MKEY, 3000, size=60)   # (several segments of 128 KB)
        dest = _add(a, format="raw", lines=[MKEY])
        assert a.loop.run_until_complete(a.state.archive.round(dest.id))
        out = os.path.join(a.tmp, "archive")
        zips = sorted(os.path.join(d, n) for d, _s, ns in os.walk(out) for n in ns
                      if n.endswith(".zip"))
        assert zips, "closed segments sent"
        from ser2netweb.history.reader import verify_path
        for z in zips:
            r = verify_path(z)
            assert r["ok"], r
        mark = a.state.archive.status(dest.id)["lines"][MKEY]["no"]
        reader = a.state.history.reader(MKEY)
        closed = [i for i in reader.segments() if i.closed and i.blocks]
        assert mark == closed[-1].blocks[-1].last_no, "up to the last closed segment"
        _stop(a)
    print("raw archive: closed segments, each zip verifies on its own  OK")


class _Notes:
    def __init__(self):
        self.sent = []

    def emit(self, event, key, name, detail="", **_kw):
        self.sent.append((event, key, name, detail))
        return True


def test_half_trigger_behind_and_missed():
    with App(config(history={"default_mb": 100, "lines": {MKEY: {"mb": 1}}})) as a:
        _start(a)
        notes = _Notes()
        a.state.notifier = notes
        _traffic(a, MKEY, 200, size=60)
        dest = _add(a, lines=[MKEY], format="text", schedule="daily")
        arch = a.state.archive
        assert a.loop.run_until_complete(arch.round(dest.id))
        # more than half of the line's size not sent: a round at once, whatever the schedule
        _traffic(a, MKEY, 10000, size=76, seed=3)
        measured = arch._measure([dest])[dest.id][MKEY]
        limit = 1024 * 1024
        assert measured["limit"] == limit and measured["unsent"] >= limit // 2, measured
        started = []

        async def fake_run(dest_id, reasons):
            started.append(reasons)
            arch._workers.pop(dest_id, None)

        arch._run = fake_run
        due = {dest.id: float("inf")}
        a.loop.run_until_complete(arch._check(due, False))
        a.loop.run_until_complete(asyncio.sleep(0))
        assert started and "half" in started[0], started
        # about to drop what it has not got: archive_behind (once)
        assert MKEY in arch.status(dest.id)["behind"], arch.status(dest.id)
        assert [n for n in notes.sent if n[0] == "archive_behind"], notes.sent
        a.loop.run_until_complete(arch._check(due, False))
        assert len([n for n in notes.sent if n[0] == "archive_behind"]) == 1, "once"
        # dropped before it was sent: said in the next file, counted, a GAP record
        _traffic(a, MKEY, 9000, size=80, seed=4)
        del arch._run
        assert a.loop.run_until_complete(arch.round(dest.id))
        st = arch.status(dest.id)
        assert st["missed"] > 0, st
        out = os.path.join(a.tmp, "archive")
        texts = sorted(os.path.join(d, n) for d, _s, ns in os.walk(out) for n in ns
                       if n.endswith(".log"))
        assert len(texts) == 2, texts
        said = [t for t in texts if "# not archived: records " in open(t + ".sha256").read()]
        assert len(said) == 1, "the next file (only) says it"
        assert open(said[0], encoding="utf-8").readline().startswith(
            "# NOT ARCHIVED: records "), "and a text file in its first line"
        gaps = [ev for ev in a.state.history.reader(MKEY).iter_events(types=["gap"])
                if "archive nas" in ev.attrs.get("why", "")]
        assert gaps and gaps[0].attrs.get("records") == st["missed"], (gaps, st["missed"])
        assert any("dropped records" in line for line in a.lines), "logged"
        _stop(a)
    print("half the line's size not sent: a round at once; about to be dropped: "
          "archive_behind once; dropped: said in the next file, counted, a GAP record  OK")


def test_missed_kept_over_a_restart():
    """3.6.1: the count of records a line dropped before a destination got them, and how
    far it went, are kept in archive-missed.json: a restart neither counts nor says the
    same records again (nor does the next file's round)."""
    with App(config(history={"default_mb": 100, "lines": {MKEY: {"mb": 1}}})) as a:
        _start(a)
        notes = _Notes()
        a.state.notifier = notes
        _traffic(a, MKEY, 200, size=60)
        dest = _add(a, lines=[MKEY], format="text", schedule="daily")
        arch = a.state.archive
        assert a.loop.run_until_complete(arch.round(dest.id))
        _traffic(a, MKEY, 20000, size=80, seed=4)   # (its oldest unsent records go)

        def dropped_said():
            return [n for n in notes.sent if n[0] == "archive_behind" and "dropped" in n[3]]

        async def no_round(dest_id, reasons):
            arch._workers.pop(dest_id, None)

        arch._run = no_round
        a.loop.run_until_complete(arch._check({dest.id: float("inf")}, False))
        missed = arch.status(dest.id)["missed"]
        assert missed > 0 and len(dropped_said()) == 1, (arch.status(dest.id), notes.sent)
        with open(arch.missed_path, encoding="utf-8") as fh:
            kept = json.load(fh)["destinations"][dest.id]
        assert kept["missed"] == missed and MKEY in kept["upto"] and MKEY in kept["seen"], kept
        a.loop.run_until_complete(arch.close())
        fresh = am.ArchiveManager(a.state)
        a.state.archive = fresh
        a.loop.run_until_complete(fresh._in("check", fresh._load))
        assert fresh.status(dest.id)["missed"] == missed, "kept over the restart"
        fresh._run = no_round
        a.loop.run_until_complete(fresh._check({dest.id: float("inf")}, False))
        assert fresh.status(dest.id)["missed"] == missed, "not counted again"
        assert len(dropped_said()) == 1, "nor said again"
        del fresh._run
        assert a.loop.run_until_complete(fresh.round(dest.id))
        assert fresh.status(dest.id)["missed"] == missed, "nor by the next file's round"
        # a deleted destination's count goes with it
        fresh.forget(dest.id)
        a.loop.run_until_complete(fresh._save_missed())
        with open(fresh.missed_path, encoding="utf-8") as fh:
            assert dest.id not in json.load(fh)["destinations"]
        _stop(a)
    print("records dropped before they were sent: counted and said once, also over a "
          "restart (archive-missed.json)  OK")


def test_missed_file_failures_and_pruning():
    """3.6.1 review: archive-missed.json is written once a check (not once a destination),
    a failing write is logged once until one works, a destination that is no longer
    configured is left out of it; BLF refused at save in the caller's language."""
    from ser2netweb import i18n

    with App(config()) as a:
        _start(a)
        arch = a.state.archive
        d1 = _add(a, name="one", lines=[MKEY], schedule="daily")
        d2 = _add(a, name="two", folder=os.path.join(a.tmp, "two"), lines=[MKEY],
                  schedule="daily")
        real_write, writes = arch._write, []

        def failing(text, path=""):
            if path == arch.missed_path:
                writes.append(path)
                raise OSError(28, "No space left on device")
            return real_write(text, path)

        async def no_round(dest_id, reasons):
            arch._workers.pop(dest_id, None)

        arch._run, arch._write = no_round, failing
        said = "archive-missed.json can't be written"
        for d in (d1, d2):
            arch._count_missed(d, MKEY, 1, 3)
        arch._status["gone-dest"] = {**arch._blank_status(), "missed": 9}
        arch._missed_upto[("gone-dest", MKEY)] = 9
        for _i in range(3):
            a.loop.run_until_complete(arch._check({d1.id: float("inf"),
                                                   d2.id: float("inf")}, False))
        assert len(writes) == 3, ("once a check, not once a destination", writes)
        assert sum(said in line for line in a.lines) == 1, "logged once"
        arch._write = real_write
        a.loop.run_until_complete(arch._check({}, False))
        with open(arch.missed_path, encoding="utf-8") as fh:
            kept = json.load(fh)["destinations"]
        assert set(kept) == {d1.id, d2.id}, ("a destination no longer configured left out",
                                              kept)
        arch._write = failing
        arch._count_missed(d1, MKEY, 4, 5)
        a.loop.run_until_complete(arch._check({}, False))
        assert sum(said in line for line in a.lines) == 2, "said again after a write worked"
        arch._write = real_write
        del arch._run
        # BLF without python-can, refused at save: in the caller's (the page's) language
        text = "BLF files are written through python-can, which is not installed: pip " \
            "install python-can"

        def no_can(fmt, kind):
            raise am.hx.FormatUnavailable(i18n._(text))

        real_check, am.hx.check = am.hx.check, no_can
        token = i18n.set_language("tr")
        try:
            try:
                _add(a, name="blf", folder=os.path.join(a.tmp, "blf"), can_format="blf")
                raise AssertionError("BLF taken without python-can")
            except ConfigError as e:
                assert str(e) == i18n.catalog("tr")[text], str(e)
        finally:
            i18n.reset(token)
            am.hx.check = real_check
        _stop(a)
    print("archive-missed.json: once a check, a failing write logged once until one works, "
          "only the destinations configured; BLF refused in the page's language  OK")


def test_command_help():
    """3.6.1: `ser2netweb --help` names the history and backup decrypt commands, and their
    own --help works."""
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
    script = os.path.join(root, "ser2netweb.py")
    r = subprocess.run([sys.executable, script, "--help"], capture_output=True, text=True,
                       timeout=120)
    assert r.returncode == 0 and "history verify PATH" in r.stdout and \
        "history export PATH" in r.stdout and "backup decrypt FILE" in r.stdout, r.stdout[-800:]
    for args, says in ((["history", "--help"], "usage: ser2netweb history"),
                       (["history", "verify", "--help"], "--anchor"),
                       (["history", "export", "--help"], "--format"),
                       (["backup", "--help"], "usage: ser2netweb backup"),
                       (["backup", "decrypt", "--help"], "--passphrase-file")):
        r = subprocess.run([sys.executable, script, *args], capture_output=True, text=True,
                           timeout=120)
        assert r.returncode == 0 and says in r.stdout, (args, r.returncode, r.stdout[-400:],
                                                        r.stderr[-400:])
    print("ser2netweb --help names history and backup decrypt; their --help works  OK")


def test_failing_and_backoff():
    with App(config()) as a:
        _start(a)
        notes = _Notes()
        a.state.notifier = notes
        _traffic(a, MKEY, 20)
        blocker = os.path.join(a.tmp, "not-a-folder")
        with open(blocker, "w") as fh:
            fh.write("x")
        dest = _add(a, folder=os.path.join(blocker, "sub"), lines=[MKEY])
        arch = a.state.archive
        for n in (1, 2, 3):
            assert a.loop.run_until_complete(arch.round(dest.id)) is False
            st = arch.status(dest.id)
            assert st["state"] == "failing" and st["failures"] == n and st["error"], st
            wait = st["next_try"] - __import__("time").time()
            assert am.backoff(n) - 5 < wait <= am.backoff(n), (n, wait)
        assert (arch.status(dest.id)["lines"].get(MKEY) or {}).get("no") is None, \
            "the watermark did not move"
        failing = [x for x in notes.sent if x[0] == "archive_failing"]
        assert len(failing) == 1 and dest.id == failing[0][1] and "3 failures" in failing[0][3]
        # while it backs off, a schedule or the half trigger does not start it; Upload now does
        started = []

        async def fake_run(dest_id, reasons):
            started.append(reasons)
            arch._workers.pop(dest_id, None)

        arch._run = fake_run
        due = {dest.id: 0.0}
        a.loop.run_until_complete(arch._check(due, False))
        a.loop.run_until_complete(asyncio.sleep(0))
        assert not started, started
        arch.upload_now(dest.id)
        a.loop.run_until_complete(arch._check(due, False))
        a.loop.run_until_complete(asyncio.sleep(0))
        assert started and "asked" in started[0], started
        del arch._run
        # fixed: it goes on from where it was
        a.loop.run_until_complete(arch.save_destination(
            {"folder": os.path.join(a.tmp, "archive")}, dest.id))
        assert arch.status(dest.id)["next_try"] is None, "a change forgets the back-off"
        assert a.loop.run_until_complete(arch.round(dest.id)) is True
        st = arch.status(dest.id)
        assert st["state"] == "ok" and st["failures"] == 0 and st["error"] == ""
        assert sorted(_numbers(os.path.join(a.tmp, "archive"))[0]) == _all_numbers(a, MKEY)
        _stop(a)
    print("failing: status, back-off, archive_failing from the 3rd failure, the watermark "
          "kept; Upload now skips the back-off  OK")


def test_backup():
    if not need("cryptography", what="encrypted configuration backups"):
        return
    real_n = crypto.LOG2_N
    crypto.LOG2_N = 10   # (fast in the test)
    try:
        with App(config()) as a:
            _start(a)
            arch = a.state.archive
            try:
                _add(a, backups=True)
            except ConfigError as e:
                assert "passphrase" in str(e)
            else:
                raise AssertionError("backups without a passphrase")
            for bad in ("short", ""):
                try:
                    a.loop.run_until_complete(arch.set_passphrase(bad))
                except ConfigError:
                    pass
                else:
                    raise AssertionError(bad)
            a.loop.run_until_complete(arch.set_passphrase("backup passphrase 1"))
            secret = a.state.config.history.archive.backup_secret
            assert secret and "backup passphrase 1" not in json.dumps(secret)
            on_disk = open(a.state.store.path, encoding="utf-8").read()
            assert "backup passphrase 1" not in on_disk, "only the key is kept"
            dest = _add(a, backups=True, lines=[MKEY])
            assert a.loop.run_until_complete(arch.round(dest.id))
            out = os.path.join(a.tmp, "archive")
            encs = sorted(os.path.join(d, n) for d, _s, ns in os.walk(out) for n in ns
                          if n.endswith(".json.enc"))
            assert len(encs) == 1 and os.sep + "config" + os.sep in encs[0], encs
            blob = open(encs[0], "rb").read()
            plain = crypto.decrypt(blob, "backup passphrase 1")
            h1 = crypto.header_of(blob)
            import time as _t
            assert h1["node"] == "4157000000000002" and h1["number"] >= int(_t.time()) - 60, h1
            config_json = open(a.state.store.path, "rb").read()
            assert plain == crypto.without_session_key(config_json)
            assert b'"secret_key"' in config_json and b'"secret_key"' not in plain, \
                "the session key is never sent (as a downloaded backup leaves it out)"
            assert "public" in json.loads(plain)["history"]["archive"]["backup_secret"]
            assert b"secret_key" not in blob
            side = open(encs[0] + ".sha256").read()
            assert side.startswith(hashlib.sha256(blob).hexdigest()) and "decrypt" in side
            assert crypto.auth_id(bytes.fromhex(secret["auth"])).hex() in side and \
                secret["auth"] not in side, "the .sha256 names the keys, never one itself"
            assert f"backup #{h1['number']} of" in side, side
            assert a.loop.run_until_complete(arch.round(dest.id))
            assert len([1 for _d, _s, ns in os.walk(out) for n in ns
                        if n.endswith(".json.enc")]) == 1, "unchanged: not sent again"
            a.loop.run_until_complete(arch.save_destination({"schedule": "daily"}, dest.id))
            assert a.loop.run_until_complete(arch.round(dest.id))
            encs = sorted((os.path.join(d, n) for d, _s, ns in os.walk(out) for n in ns
                           if n.endswith(".json.enc")), key=os.path.getmtime)
            assert len(encs) == 2, "config.json changed: sent"
            h2 = crypto.header_of(open(encs[-1], "rb").read())
            assert h2["number"] > h1["number"], "a larger number for each config.json"
            # L2: archive.json lost (a node rebuilt): the numbers still go up
            arch._backup_no = {}
            for d in a.state.config.history.archive.destinations:
                (arch._marks.get(d.id) or {}).pop("backup", None)
            assert a.loop.run_until_complete(arch.round(dest.id))
            encs = sorted((os.path.join(d, n) for d, _s, ns in os.walk(out) for n in ns
                           if n.endswith(".json.enc")), key=os.path.getmtime)
            h3 = crypto.header_of(open(encs[-1], "rb").read())
            assert h3["number"] >= h2["number"] or h3["number"] >= int(_t.time()) - 60, \
                (h2, h3)
            # T6: a new passphrase gives both keys anew; the older backups still open with
            # the old passphrase (and only with it)
            a.loop.run_until_complete(arch.set_passphrase("backup passphrase 2"))
            secret2 = a.state.config.history.archive.backup_secret
            assert secret2["auth"] != secret["auth"] and secret2["public"] != secret["public"]
            assert crypto.decrypt(blob, "backup passphrase 1")
            # N16: two passphrase changes at once run their scrypt one after the other
            running, most = [0], [0]
            real_derive = crypto.derive

            def slow(*args, **kw):
                running[0] += 1
                most[0] = max(most[0], running[0])
                try:
                    import time as _t
                    _t.sleep(0.2)
                    return real_derive(*args, **kw)
                finally:
                    running[0] -= 1

            crypto.derive = slow
            try:
                async def both():
                    await asyncio.gather(arch.set_passphrase("backup passphrase 3"),
                                         arch.set_passphrase("backup passphrase 4"))

                a.loop.run_until_complete(both())
            finally:
                crypto.derive = real_derive
            assert most[0] == 1, most
            # removing the passphrase stops the backups everywhere
            a.loop.run_until_complete(arch.set_passphrase(None))
            assert not a.state.config.history.archive.backup_secret
            assert not a.state.config.history.archive.get(dest.id).backups
            _stop(a)
    finally:
        crypto.LOG2_N = real_n
    print("configuration backups: only with the passphrase (only its key kept), encrypted, "
          "sent again when config.json changed  OK")


def test_config_section():
    from ser2netweb.config import AppConfig
    c = AppConfig.from_dict(config(history={"archive": {"destinations": [
        {"id": "00000000000000aa", "name": "ok", "protocol": "sftp", "host": "h",
         "credentials": {"password": "pw"}},
        {"name": "plain", "protocol": "ftp", "host": "h"},
        {"name": "bad template", "protocol": "folder", "folder": ABS_X, "template": "{nope}"},
        {"name": "backups", "protocol": "folder", "folder": ABS_X, "backups": True},
        "nonsense"]}}))
    names = [d.name for d in c.history.archive.destinations]
    assert names == ["ok", "backups"], names
    assert not c.history.archive.get(c.history.archive.destinations[1].id).backups
    notes = " ".join(c.load_notes)
    assert "Plain FTP" in notes and "not a field" in notes and "not an object" in notes, notes
    assert "pw" not in notes
    d = c.history.to_dict()
    assert d["archive"]["destinations"][0]["credentials"] == {"password": "pw"}
    assert "archive" not in AppConfig.from_dict(config()).history.to_dict(), \
        "no section while there is none"
    c.validate_for_save()
    # SMB only with a user name and a password (never the machine's own sign-in); a path is
    # this system's full path (C:\\x is none on Linux); a UNC folder only with the service
    # account tick (Windows)
    c = AppConfig.from_dict(config(history={"archive": {"destinations": [
        {"name": "smb-anon", "protocol": "smb", "host": "nas", "folder": "share/x"},
        {"name": "smb-ok", "protocol": "smb", "host": "nas", "folder": "share/x",
         "username": "u", "credentials": {"password": "p"}},
        {"name": "drive", "protocol": "folder", "folder": "C:\\archive"},
        {"name": "unc", "protocol": "folder", "folder": "\\\\nas\\share"},
        {"name": "unc-ok", "protocol": "folder", "folder": "\\\\nas\\share",
         "service_account": True}]}}))
    names = [d.name for d in c.history.archive.destinations]
    notes = " ".join(c.load_notes)
    assert "SMB needs a user name and a password" in notes, notes
    if os.name == "nt":
        assert names == ["smb-ok", "drive", "unc-ok"], names
        assert "service account" in notes, notes
    else:
        assert names == ["smb-ok"], names
        assert notes.count("full path") == 3, notes
    print("config: history.archive read with notes, written only when there is one; SMB "
          "needs its own account; this system's full paths; UNC only as the service "
          "account  OK")


def test_history_restart():
    """H2: a line whose history is deleted and begun again (its record numbers restart):
    the destination takes the new history from its first record, and says so."""
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 50)
        dest = _add(a, lines=[MKEY])
        arch = a.state.archive
        assert a.loop.run_until_complete(arch.round(dest.id))
        old = arch.status(dest.id)["lines"][MKEY]["no"]
        h = a.state.history
        a.loop.run_until_complete(h.set_line(MKEY, {"off": True}))
        a.loop.run_until_complete(h.delete(MKEY))
        a.loop.run_until_complete(h.set_line(MKEY, {}))
        _traffic(a, MKEY, 10, seed=5)
        new_records = _all_numbers(a, MKEY)
        assert new_records[-1] < old, (new_records, old)   # (numbers below the watermark)
        assert a.loop.run_until_complete(arch.round(dest.id))
        out = os.path.join(a.tmp, "archive")
        nos, files = _numbers(out)
        assert len(files) == 2, files
        assert [n for n in nos if n <= new_records[-1]][-len(new_records):] == new_records, \
            "every record of the new history sent"
        newest = max(files, key=lambda f: open(f + ".sha256").read().count("began again"))
        assert "history began again" in open(newest + ".sha256").read()
        st = arch.status(dest.id)
        assert st["restarts"] == 1 and st["lines"][MKEY]["no"] == new_records[-1] + 1 or \
            st["lines"][MKEY]["no"] >= new_records[-1], st
        assert any("began again" in line for line in a.lines)
        # and it goes on normally after
        _traffic(a, MKEY, 5, seed=6)
        assert a.loop.run_until_complete(arch.round(dest.id))
        nos3, files3 = _numbers(out)
        assert len(files3) == 3, files3
        third = [f for f in files3 if f not in files]
        with open(third[0], encoding="utf-8") as fh:
            got = [json.loads(x)["no"] for x in fh if x.strip()]
        assert got and got[0] > new_records[-1], (got, new_records)
        assert arch.status(dest.id)["restarts"] == 1, "no restart seen again"
        _stop(a)
    print("history began again: sent from its first record, said in the next file, counted, "
          "logged  OK")


def test_output_cap_and_disk_room():
    """H3: a file is at most FILE_OUTPUT_MAX bytes as written (an export cut there goes on in
    the next file, no gap, no overlap), gzip-compressed while written, and never takes the
    data disk below its floor: without room the round fails and nothing is deleted."""
    real = (am.FILE_OUTPUT_MAX, am.FILE_OUTPUT_MIN, am.SPACE_CHECK_BYTES)
    try:
        am.FILE_OUTPUT_MAX, am.FILE_OUTPUT_MIN = 96 * 1024, 1024
        with App(config()) as a:
            _start(a)
            _traffic(a, MKEY, 3000, size=40)
            dest = _add(a, lines=[MKEY], format="jsonl", gzip=False)
            arch = a.state.archive
            assert a.loop.run_until_complete(arch.round(dest.id)), arch.status(dest.id)
            out = os.path.join(a.tmp, "archive")
            nos, files = _numbers(out)
            assert len(files) >= 3, files
            assert all(os.path.getsize(f) <= 96 * 1024 + 70 * 1024 for f in files), \
                [os.path.getsize(f) for f in files]
            assert sorted(nos) == _all_numbers(a, MKEY) and len(nos) == len(set(nos)), \
                "cut files: no gap, no overlap"
            # gzip: written compressed (the file in .archive-tmp is the .gz itself)
            dest2 = _add(a, name="gz", lines=[MKEY], format="jsonl", gzip=True,
                         folder=os.path.join(a.tmp, "gz"))
            made = []
            real_sink = am._Sink

            class Spy(real_sink):
                def __init__(self, path, gz, *args):
                    made.append((path, gz))
                    super().__init__(path, gz, *args)

            am._Sink = Spy
            try:
                assert a.loop.run_until_complete(arch.round(dest2.id))
            finally:
                am._Sink = real_sink
            assert made and all(gz for _p, gz in made), made
            gzs = [os.path.join(d, n) for d, _s, ns in os.walk(os.path.join(a.tmp, "gz"))
                   for n in ns if n.endswith(".gz")]
            assert gzs and all(open(f, "rb").read(2) == b"\x1f\x8b" for f in gzs)
            # not enough room above the floor: refused before a byte is written
            _traffic(a, MKEY, 50, seed=8)
            mark = arch.status(dest.id)["lines"][MKEY]["no"]
            real_space = am.storage.space
            total = 64 * 1024**3
            am.storage.space = lambda _p: (am.storage.floor(total) + 1024 * 1024, total)
            try:
                assert a.loop.run_until_complete(arch.round(dest.id)) is False
            finally:
                am.storage.space = real_space
            st = arch.status(dest.id)
            assert st["state"] == "failing" and "free above its floor" in st["error"], st
            assert st["lines"][MKEY]["no"] == mark and not os.listdir(arch.tmp)
            # the disk filling up while a file is made: it stops, nothing left behind
            am.SPACE_CHECK_BYTES = 1
            rooms = iter([10**12] + [0] * 1000)
            arch._room = lambda _dest_id: next(rooms)
            try:
                assert a.loop.run_until_complete(arch.round(dest.id)) is False
            finally:
                del arch._room
            assert "almost full" in arch.status(dest.id)["error"]
            assert not os.listdir(arch.tmp)
            assert arch.status(dest.id)["lines"][MKEY]["no"] == mark
            _stop(a)
    finally:
        am.FILE_OUTPUT_MAX, am.FILE_OUTPUT_MIN, am.SPACE_CHECK_BYTES = real
    print("files: at most FILE_OUTPUT_MAX as written (cut files without gap or overlap), "
          "gzip while written, never below the disk's floor  OK")


def test_line_isolation():
    """M1 / N4 / N5: a line that fails, whatever it raised, does not stop the others (the
    destination is partial); it waits for its own back-off (not made again at every check,
    the triggers don't start rounds for it), Upload now tries it at once."""
    with App(config(history={"default_mb": 100, "lines": {MKEY: {"mb": 1}}})) as a:
        _start(a)
        notes = _Notes()
        a.state.notifier = notes
        _traffic(a, MKEY, 20)
        a.state.history.line(BKEY).event("bus-state", state="error-active")
        a.state.history.store(BKEY).flush().result(timeout=60)
        out = os.path.join(a.tmp, "archive")
        os.makedirs(out)
        with open(os.path.join(out, "PLC_1"), "w") as fh:   # (the mapping's folder can't be)
            fh.write("x")
        dest = _add(a, template="{line}/{seq}.{ext}", format="csv", schedule="daily")
        arch = a.state.archive
        made = []
        real_make = arch._make

        def counting(reader, key, *args):
            made.append(key)
            return real_make(reader, key, *args)

        arch._make = counting
        for n in (1, 2, 3):
            assert a.loop.run_until_complete(arch.round(dest.id, ["asked"])) is False
            st = arch.status(dest.id)
            assert st["state"] == "partial" and MKEY in st["line_errors"], st
            assert st["next_try"] is None, "no back-off: the healthy lines go on"
            assert st["line_next_try"][MKEY] > am._now() + am.backoff(n) - 5, st
        assert os.path.isfile(os.path.join(out, "bench", "000001.log")), "the CAN bus went"
        failing = [x for x in notes.sent if x[0] == "archive_failing"]
        assert len(failing) == 1 and failing[0][1] == f"{dest.id}:{MKEY}", failing
        # N5: in its back-off the line is not made again, by a round or by the watcher, even
        # with more than half of its size not sent
        _traffic(a, MKEY, 9000, size=76, seed=3)
        before = made.count(MKEY)
        a.loop.run_until_complete(arch.round(dest.id))
        due = {dest.id: float("inf")}
        for _ in range(3):
            a.loop.run_until_complete(arch._check(due, False))
            task = arch._workers.get(dest.id)
            if task is not None:
                a.loop.run_until_complete(task)
        assert made.count(MKEY) == before, (made.count(MKEY), before)
        assert arch.status(dest.id)["state"] == "partial"
        # N4: an error that is no upload error (a bug, a reader that raises) stays the line's
        real_send = arch._send_line

        async def broken(d, conn, key):
            if key == BKEY:
                raise RuntimeError("a reader that raises")
            return await real_send(d, conn, key)

        arch._send_line = broken
        os.remove(os.path.join(out, "PLC_1"))
        try:
            assert a.loop.run_until_complete(arch.round(dest.id, ["asked"])) is False
        finally:
            del arch._send_line
        st = arch.status(dest.id)
        assert st["state"] == "partial" and list(st["line_errors"]) == [BKEY], st
        assert "RuntimeError" in st["line_errors"][BKEY], st
        assert os.path.isdir(os.path.join(out, "PLC_1")), "the mapping went after all"
        assert a.loop.run_until_complete(arch.round(dest.id, ["asked"])) is True
        st = arch.status(dest.id)
        assert st["state"] == "ok" and not st["line_errors"] and not st["line_next_try"], st
        # N4: BLF without python-can is refused when the destination is saved
        import sys as _sys
        real_can = _sys.modules.get("can")
        _sys.modules["can"] = None
        try:
            try:
                a.loop.run_until_complete(arch.save_destination({"can_format": "blf"}, dest.id))
            except ConfigError as e:
                assert "python-can" in str(e), e
            else:
                raise AssertionError("BLF saved without python-can")
        finally:
            if real_can is None:
                del _sys.modules["can"]
            else:
                _sys.modules["can"] = real_can
        del arch._make
        _stop(a)
    print("one failing line, whatever it raised: the others go on, the destination partial, "
          "the line in its own back-off (not made again meanwhile), archive_failing for it "
          "from its 3rd failure; BLF without python-can refused at save  OK")


def test_lost_answer_no_duplicate():
    """M2: the file went up but the answer was lost: the next round finds it in place and
    finishes it (watermark, .sha256) instead of sending it again."""
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 40)
        dest = _add(a, lines=[MKEY])
        arch = a.state.archive
        real = FolderDestination._rename
        calls = []

        def lossy(self, old, new):
            real(self, old, new)
            if not calls:
                calls.append(new)
                raise ConnectionResetError("the answer got lost")

        FolderDestination._rename = lossy
        try:
            assert a.loop.run_until_complete(arch.round(dest.id)) is False
        finally:
            FolderDestination._rename = real
        out = os.path.join(a.tmp, "archive")
        nos, files = _numbers(out)
        assert len(files) == 1 and calls, files
        assert not os.path.exists(files[0] + ".sha256"), "no sidecar yet"
        assert a.loop.run_until_complete(arch.round(dest.id)) is True
        nos2, files2 = _numbers(out)
        assert files2 == files and nos2 == nos, "not sent again"
        assert os.path.exists(files[0] + ".sha256")
        assert arch.status(dest.id)["lines"][MKEY]["no"] >= nos[-1]
        assert any("in place already" in line for line in a.lines)
        _stop(a)
    print("a lost answer: the file found in place and finished, never sent twice  OK")


def test_cancel():
    """L7: stopping ends a copy and an export at once."""
    import threading
    stop = threading.Event()
    stop.set()
    with tempfile.TemporaryDirectory() as tmp:
        sink = am._Sink(os.path.join(tmp, "f"), False, 10**6, lambda: None, stop)
        try:
            sink.write(b"x")
        except UploadError as e:
            assert "stopped" in str(e)
        else:
            raise AssertionError("written after the stop")
        finally:
            sink.close()
        d = FolderDestination(types.SimpleNamespace(protocol="folder", folder=tmp, id="x"))
        d.cancel = stop
        try:
            asyncio.run(d.put(b"data", "a.log"))
        except UploadError as e:
            assert "stopped" in str(e)
        else:
            raise AssertionError("copied after the stop")
    print("stopping ends a copy and an export  OK")


def _files_of(out):
    return sorted(os.path.relpath(os.path.join(d, n), out).replace(os.sep, "/")
                  for d, _s, ns in os.walk(out) for n in ns)


def test_export_error_keeps_watermark():
    """An export that can't read the history on (export.ExportError in the middle of the
    file): that file is not sent and leaves nothing behind, the line's watermark stays, the
    other lines go on over the same connection; the next round sends it whole."""
    from ser2netweb.history import export as hx
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 40)
        a.state.history.line(BKEY).event("bus-state", state="error-active")
        a.state.history.store(BKEY).flush().result(timeout=60)
        dest = _add(a, template="{line}/{seq}.{ext}")
        arch = a.state.archive
        out = os.path.join(a.tmp, "archive")
        real_export, real_open = hx.iter_export, arch._open
        opened = []

        def broken(reader, fmt, *args, **kw):
            it = real_export(reader, fmt, *args, **kw)
            if kw.get("key") != MKEY:
                yield from it
                return
            yield next(it)
            raise hx.ExportError(f"the history of {MKEY} can't be read on (segment 1: gone)")

        def counting(d, **kw):
            opened.append(d.id)
            return real_open(d, **kw)

        hx.iter_export, arch._open = broken, counting
        try:
            assert a.loop.run_until_complete(arch.round(dest.id)) is False
        finally:
            hx.iter_export = real_export
            del arch._open
        st = arch.status(dest.id)
        assert st["state"] == "partial", st
        assert "could not be made" in st["line_errors"][MKEY], st
        assert "segment 1: gone" in st["line_errors"][MKEY], st
        assert (st["lines"].get(MKEY) or {}).get("no") is None, st["lines"]
        assert opened == [dest.id], "nothing was sent for it: the connection was kept"
        names = _files_of(out)
        assert names == ["bench/000001.log", "bench/000001.log.sha256"], names
        assert not os.listdir(arch.tmp), "the file being made was removed"
        # the next round (Upload now: the line waits for its own back-off otherwise): the
        # whole line, from its first record
        assert a.loop.run_until_complete(arch.round(dest.id, ["asked"])) is True
        nos, files = _numbers(out)
        assert nos == _all_numbers(a, MKEY) and len(files) == 1, (nos, files)
        # a raw archive whose segment can't be read (write_archive strict): not made either
        real_write = am.write_archive

        def gone(folder, path, **kw):
            assert kw.get("strict") is True, kw
            with open(path, "wb") as fh:
                fh.write(b"PK partial")
            raise FileNotFoundError(2, "No such file or directory")

        p = am.Plan(after=0, upto=40, missed=None, seqs=(1, 1), more=False)
        am.write_archive = gone
        try:
            arch._make(a.state.history.reader(MKEY), MKEY, "PLC 1", "raw", False, p, None,
                       dest)
        except am.NotMade as e:
            assert "raw archive of segments 1-1" in str(e), e
        else:
            raise AssertionError("a raw archive made of a segment that can't be read")
        finally:
            am.write_archive = real_write
        assert not os.listdir(arch.tmp)
        _stop(a)
    print("an export that fails on the way: the file not sent, nothing left, the watermark "
          "kept, the other lines on the same connection; sent whole next round  OK")


def test_own_threads():
    """The files are made and sent in the archive's own threads (never the loop's default
    ones, which open serial ports and save config.json, nor the History tab's); the
    watcher looks at the lines in its own; close() lets them go."""
    import threading
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 20)
        dest = _add(a, lines=[MKEY])
        arch = a.state.archive
        seen = {}
        real_make, real_put, real_measure = arch._make, FolderDestination._put, arch._measure

        def where(what, fn):
            def wrapped(*args, **kw):
                seen.setdefault(what, set()).add(threading.current_thread().name)
                return fn(*args, **kw)
            return wrapped

        arch._make = where("make", real_make)
        arch._measure = where("measure", real_measure)
        FolderDestination._put = where("put", real_put)
        try:
            assert a.loop.run_until_complete(arch.round(dest.id)) is True
            a.loop.run_until_complete(arch._check({}, True))
        finally:
            del arch._make, arch._measure
            FolderDestination._put = real_put
        for what, pool in (("make", "make"), ("put", "upload"), ("measure", "check")):
            assert seen[what] and all(n.startswith(f"history-archive-{pool}")
                                      for n in seen[what]), seen
        # T8: a Test connection in threads of its own, the passphrase in the admin's
        got = a.loop.run_until_complete(arch.test(dest))
        assert got["ok"], got
        assert set(arch._pools) == {"upload", "make", "check", "test"}
        assert arch._pools["make"]._max_workers == am.THREADS["make"] == 1, \
            "one file made at a time (T3)"
        assert arch._pools["upload"]._max_workers == am.THREADS["upload"]
        a.loop.run_until_complete(arch.close())
        assert arch._pools == {}, "close() lets its threads go"
        _stop(a)
    print("the archive's own threads: files made one at a time (history-archive-make), sent "
          "in history-archive-upload, the watcher in history-archive-check, a Test "
          "connection in history-archive-test, let go at close()  OK")


def test_blf_records_cap():
    """A BLF file is made whole before it is sent: at most export.BLF_RECORDS_MAX records
    (whole blocks); the rest goes in the next file, without gap or overlap."""
    ns = types.SimpleNamespace
    infos = [ns(seq=1, blocks=[ns(first_no=1, last_no=10, nrec=10),
                               ns(first_no=11, last_no=20, nrec=10)]),
             ns(seq=2, blocks=[ns(first_no=21, last_no=30, nrec=10)])]
    assert am.records_cap(infos, 5, 30, 15) == 10
    assert am.records_cap(infos, 5, 30, 100) == 30
    assert am.records_cap(infos, 10, 25, 15) == 20
    assert am.records_cap(infos, 0, 30, 5) == 10, "the first block at least"
    rng = am._Range(ns(segments=lambda: infos), 12, 21, narrow=True)
    assert [(i.seq, [b.first_no for b in i.blocks]) for i in rng.segments()] == \
        [(1, [11]), (2, [21])], "only the blocks of the range"
    if not need("can", what="BLF archive files (python-can)"):
        return
    from ser2netweb.can.formats import read_frames
    from ser2netweb.can.frame import Frame
    from ser2netweb.history import export as hx
    with App(config()) as a:
        _start(a)
        line, st = a.state.history.line(BKEY), a.state.history.store(BKEY)
        base = 1_797_000_000 * 10**9
        for batch in range(3):   # (a block each)
            line.can_rx([Frame(batch * 40 + i + 1, base + (batch * 40 + i) * 10**6, 0,
                               0x100 + batch, 0, 2, (batch * 40 + i).to_bytes(2, "big"), 0)
                         for i in range(40)])
            st.flush().result(timeout=60)
        nrecs = [b.nrec for i in a.state.history.reader(BKEY).segments() for b in i.blocks]
        assert len(nrecs) >= 3, nrecs
        dest = _add(a, lines=[BKEY], can_format="blf", template="{line}/{seq}.{ext}")
        real = hx.BLF_RECORDS_MAX
        hx.BLF_RECORDS_MAX = nrecs[0] + nrecs[1] - 1   # (two blocks don't fit in a file)
        try:
            assert a.loop.run_until_complete(a.state.archive.round(dest.id)) is True
        finally:
            hx.BLF_RECORDS_MAX = real
        out = os.path.join(a.tmp, "archive")
        files = [n for n in _files_of(out) if n.endswith(".blf")]
        assert len(files) >= 2, files
        got = []
        for name in files:
            with open(os.path.join(out, name), "rb") as fh:
                got += [int.from_bytes(bytes(r.frame.data), "big")
                        for r in read_frames(fh, "blf")]
        assert sorted(got) == list(range(120)) and len(set(got)) == 120, got
        _stop(a)
    print("BLF: at most BLF_RECORDS_MAX records a file (whole blocks), the rest in the next "
          "file without gap or overlap  OK")


def _lossy_rename():
    """FolderDestination._rename that renames, then loses its first answer."""
    real = FolderDestination._rename
    calls = []

    def lossy(self, old, new):
        real(self, old, new)
        if not calls:
            calls.append(new)
            raise ConnectionResetError("the answer got lost")

    return real, lossy, calls


def test_restart_after_lost_answer():
    """N2: a file's answer lost, then the line's history deleted and begun again before
    the next round: the old file is finished as the old history's, the new history goes
    from its first record (nothing of it skipped)."""
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 100)
        dest = _add(a, lines=[MKEY])
        arch = a.state.archive
        assert a.loop.run_until_complete(arch.round(dest.id)) is True
        _traffic(a, MKEY, 100, seed=3)
        real, lossy, calls = _lossy_rename()
        FolderDestination._rename = lossy
        try:
            assert a.loop.run_until_complete(arch.round(dest.id)) is False
        finally:
            FolderDestination._rename = real
        intent = arch._marks[dest.id]["lines"][MKEY]["intent"]
        assert intent["gen"] is not None and calls
        h = a.state.history
        a.loop.run_until_complete(h.set_line(MKEY, {"off": True}, user="admin"))
        a.loop.run_until_complete(h.delete(MKEY, user="admin"))
        a.loop.run_until_complete(h.set_line(MKEY, {}, user="admin"))
        _traffic(a, MKEY, 300, seed=9)
        new = _all_numbers(a, MKEY)
        out = os.path.join(a.tmp, "archive")
        before, _files = _numbers(out)
        assert a.loop.run_until_complete(arch.round(dest.id, ["asked"])) is True
        after, files = _numbers(out)
        from collections import Counter
        sent = sorted((Counter(after) - Counter(before)).elements())
        assert set(new) <= set(sent), sorted(set(new) - set(sent))[:5]
        assert os.path.exists(calls[0] + ".sha256") or any(
            os.path.exists(f + ".sha256") for f in files), "the old file finished"
        assert arch.status(dest.id)["restarts"] >= 1
        _stop(a)
    print("a lost answer, then the history begun again: the old file finished as the old "
          "history's, the new history sent from its first record  OK")


def test_damaged_manifest_same_history():
    """N13: a manifest.json damaged and written again (a new created_ns) is still the same
    history while its segments are: nothing is sent twice, no "began again"."""
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 300)
        dest = _add(a, lines=[MKEY])
        arch = a.state.archive
        assert a.loop.run_until_complete(arch.round(dest.id)) is True
        assert arch._marks[dest.id]["lines"][MKEY]["seg"], "the segment is kept"
        out = os.path.join(a.tmp, "archive")
        a.loop.run_until_complete(arch.close())
        a.loop.run_until_complete(a.state.history.close())
        folder = os.path.join(a.state.data_dir, "history", MKEY)
        with open(os.path.join(folder, "manifest.json"), "wb") as fh:
            fh.write(b"\x00" * 10)
        _start(a)
        a.loop.run_until_complete(arch.start())
        _traffic(a, MKEY, 5, seed=4)
        assert a.loop.run_until_complete(arch.round(dest.id)) is True
        nos, files = _numbers(out)
        assert len(nos) == len(set(nos)), "nothing sent twice"
        assert sorted(nos) == _all_numbers(a, MKEY), "nothing left out"
        assert arch.status(dest.id)["restarts"] == 0
        assert any("manifest was written again" in x for x in a.lines)
        # a history really begun again (other segments) still counts as one
        mark = dict(arch._marks[dest.id]["lines"][MKEY])
        infos = a.state.history.reader(MKEY).segments()
        assert not am.restarted({**mark, "gen": 1}, 2, infos)
        assert am.restarted({**mark, "gen": 1, "seg": [mark["seg"][0], 7]}, 2, infos)
        assert am.restarted({**mark, "gen": 1, "seg": None}, 2, infos)
        _stop(a)
    print("a damaged manifest.json written again: the same history (its segments are), "
          "nothing sent twice  OK")


def test_intent_names_the_file_tried():
    """N12: the intent names each name tried (a taken one moves it to -2), and a file
    whose size the server does not tell is sent again, never taken as done."""
    async def run():
        arch = am.ArchiveManager(types.SimpleNamespace(data_dir=tempfile.gettempdir()))
        tried = []

        class Taken(_Recorder):
            async def put(self, src, path):
                tried.append((path, dict(arch._marks)))
                if len(tried) == 1:
                    raise NameTaken(path)
                await super().put(src, path)

        conn = Taken()

        async def before(name):
            arch._marks["x"] = name

        got = await arch._put_new(conn, b"data", "a/b.log", "log", before)
        assert got == "a/b-2.log" and [t[0] for t in tried] == ["a/b.log", "a/b-2.log"]
        assert [t[1]["x"] for t in tried] == ["a/b.log", "a/b-2.log"], "noted before each try"
    asyncio.run(run())
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 30)
        dest = _add(a, lines=[MKEY])
        arch = a.state.archive
        real, lossy, calls = _lossy_rename()
        FolderDestination._rename = lossy
        try:
            assert a.loop.run_until_complete(arch.round(dest.id)) is False
        finally:
            FolderDestination._rename = real
        out = os.path.join(a.tmp, "archive")
        real_size = FolderDestination._size

        def unknown(self, path):   # (an FTP server that answers SIZE 550, found by NLST)
            return -1 if real_size(self, path) is not None else None

        FolderDestination._size = unknown
        try:
            assert a.loop.run_until_complete(arch.round(dest.id)) is True
        finally:
            FolderDestination._size = real_size
        nos, files = _numbers(out)
        assert len(files) == 2 and sorted(set(nos)) == _all_numbers(a, MKEY), files
        assert any("be told to be this file" in x for x in a.lines)
        _stop(a)
    print("the intent names the file before each try; a size not told: sent again (a "
          "duplicate, not a gap)  OK")


def test_clock_back_and_room():
    """N14: a clock set back does not stall the hourly / daily schedule; N9: the room a
    file may take is above the shared floor (H1 of the combined reviews: the history keeps
    a floor of its own above it, storage.history_floor(), and counts the files as free)."""
    with App(config()) as a:
        _start(a)
        dest = _add(a, lines=[MKEY])
        arch = a.state.archive
        now = am._now()
        due = {dest.id: now + 30 * 24 * 3600}   # (planned while the clock was a month ahead)
        a.loop.run_until_complete(arch._check(due, False))
        assert due[dest.id] <= now + 3600 + am.SPREAD_S + 5, due[dest.id] - now
        from ser2netweb import storage
        free, total = storage.space(a.state.data_dir)
        room = arch._room(dest.id)
        floor = storage.floor(total)
        assert abs(room - (free - floor)) < 64 * 1024 * 1024, (room, free, floor)
        assert storage.history_floor(total) > floor + arch.margin() + am.FILE_OUTPUT_MIN
        _stop(a)
    print("the schedule after the clock went back; room above the shared floor  OK")


def test_folder_links_and_leftovers():
    """N10 / N17: no folder is made through a link, a planted temporary file (a link, a
    second hard link) is refused, our own temporary file goes after a NameTaken."""
    async def run(tmp):
        out = os.path.join(tmp, "out")
        outside = os.path.join(tmp, "outside")
        os.makedirs(out)
        os.makedirs(outside)
        dest = types.SimpleNamespace(protocol="folder", folder=out, id="00000000000000ab")
        d = FolderDestination(dest, salt="node-1")
        if _symlink(outside, os.path.join(out, "line")):
            try:
                await d.put(b"x", "line/2026/a.log")
            except UploadError as e:
                assert "outside" in str(e), e
            else:
                raise AssertionError("written through a link")
            assert os.listdir(outside) == [], "nothing made outside"
            os.remove(os.path.join(out, "line"))
        # a planted temporary name: a link to another file, a second hard link
        target = os.path.join(outside, "victim")
        with open(target, "wb") as fh:
            fh.write(b"keep")
        tmpname = os.path.join(out, temp_name("b.log", d.token("b.log")))
        for plant in ("symlink", "link"):
            try:
                getattr(os, plant)(target, tmpname)
            except (OSError, NotImplementedError, AttributeError):
                continue   # (this system or account can't make one)
            try:
                await d.put(b"data", "b.log")
            except UploadError as e:
                assert "temporary" in str(e), e
            else:
                raise AssertionError(f"wrote through a planted {plant}")
            assert open(target, "rb").read() == b"keep"
            os.remove(tmpname)
        # our own temporary file from a try before (a plain file) is written over
        with open(tmpname, "wb") as fh:
            fh.write(b"old try")
        await d.put(b"data", "b.log")
        assert open(os.path.join(out, "b.log"), "rb").read() == b"data"
        assert not os.path.exists(tmpname)
        # a name taken: NameTaken, and our temporary file does not stay behind
        try:
            await d.put(b"other", "b.log")
        except NameTaken:
            pass
        else:
            raise AssertionError("replaced")
        assert not [n for n in os.listdir(out) if n.endswith(".part")], os.listdir(out)
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(run(tmp))
    print("folder: no folder through a link, no write through a planted temporary name, no "
          ".part left after a taken name  OK")


def test_allowed_folders():
    """#228: an allow list of folders for folder destinations, set only in config.json
    (history.archive.allowed_folders) or SER2NETWEB_ARCHIVE_FOLDERS (which wins when set):
    folders compared resolved (links, "..", on Windows letter case, slashes, \\\\?\\ and
    UNC); a destination outside refused when saved and tested, a saved one's round and every
    write checked again; unrestricted without it; kept through the web UI's saves."""
    from ser2netweb.config import (AppConfig, ArchiveSettings, archive_allowed_folders,
                                   archive_folder_inside, archive_folder_key,
                                   archive_folder_refused)
    # Windows' rules, as strings (elsewhere: ntpath, nothing resolved; on Windows the paths
    # are resolved, which would look for the server "nas")
    w = dict(windows=True)
    if os.name != "nt":
        assert archive_folder_key("D:/Archive/x/..\\y\\", **w) == "d:\\archive\\y"
        assert archive_folder_inside("d:\\ARCHIVE\\line", ["D:\\archive"], **w)
        assert archive_folder_inside("\\\\?\\D:\\archive\\l", ["D:\\archive\\"], **w)
        assert archive_folder_inside("\\\\?\\UNC\\nas\\share\\s2n", ["\\\\NAS\\Share"], **w)
        assert archive_folder_inside("\\\\.\\UNC\\nas\\share\\s2n", ["\\\\NAS\\Share"], **w)
        assert archive_folder_key("\\\\.\\UNC\\nas\\share\\sub\\..\\x", **w) == "\\\\nas\\share\\x"
        assert archive_folder_inside("//nas/share/x", ["\\\\nas\\share"], **w)
        assert not archive_folder_inside("D:\\archive\\..\\Windows", ["D:\\archive"], **w)
        assert not archive_folder_inside("D:\\archive2", ["D:\\archive"], **w)
        assert not archive_folder_inside("\\\\nas\\other", ["\\\\nas\\share"], **w)
    # the list: the environment wins when set and not empty; entries that are no full path
    # are left out (a list with none left allows nothing); none set: any folder
    s = ArchiveSettings(allowed_folders=["/mnt/a"])
    env = {"SER2NETWEB_ARCHIVE_FOLDERS": "/srv/x:relative:/srv/y"}
    assert archive_allowed_folders(s, env, windows=False) == (
        ["/srv/x", "/srv/y"], "SER2NETWEB_ARCHIVE_FOLDERS")
    assert archive_allowed_folders(s, {"SER2NET_ARCHIVE_FOLDERS": "/old"}, windows=False) == (
        ["/old"], "SER2NET_ARCHIVE_FOLDERS")
    assert archive_allowed_folders(s, {"SER2NETWEB_ARCHIVE_FOLDERS": " "}, windows=False) == (
        ["/mnt/a"], "history.archive.allowed_folders")
    assert archive_allowed_folders(ArchiveSettings(), {}, windows=False) == (None, "")
    assert archive_allowed_folders(None, {"SER2NETWEB_ARCHIVE_FOLDERS": "D:\\a;\\\\n\\s"},
                                   windows=True)[0] == ["D:\\a", "\\\\n\\s"]
    assert archive_folder_refused("/anything", None, "") is None
    # config.json: read, written back as it was, never added; a string is one folder,
    # something else allows nothing (with a note)
    said = []
    a = ArchiveSettings.from_dict({"allowed_folders": [ABS_X, "rel", 5]}, said)
    assert a.allowed_folders == [ABS_X] and len(said) == 2 and not a.empty(), (a, said)
    assert a.to_dict()["allowed_folders"] == [ABS_X]
    assert ArchiveSettings.from_dict({"allowed_folders": ABS_X}).allowed_folders == [ABS_X]
    said = []
    assert ArchiveSettings.from_dict({"allowed_folders": {"x": 1}}, said).allowed_folders == []
    assert said and "no folder destination is used" in said[0], said
    assert "allowed_folders" not in ArchiveSettings.from_dict({}).to_dict()
    assert ArchiveSettings.from_dict({}).empty()
    kept = os.environ.pop("SER2NETWEB_ARCHIVE_FOLDERS", None), \
        os.environ.pop("SER2NET_ARCHIVE_FOLDERS", None)
    try:
        with App(config()) as app:
            _start(app)
            _traffic(app, MKEY, 20)
            inside = os.path.join(app.tmp, "allowed")
            outside = os.path.join(app.tmp, "elsewhere")
            os.makedirs(inside)
            os.makedirs(outside)
            dest = _add(app, folder=os.path.join(inside, "nas"), lines=[MKEY])   # (none set)
            arch = app.state.archive
            app.state.config.history.archive.allowed_folders = [inside]
            # a folder outside, by its path, through "..", through a link: refused, with why
            ways = [outside, os.path.join(inside, "..", "elsewhere")]
            if _symlink(outside, os.path.join(inside, "link")):
                ways.append(os.path.join(inside, "link", "x"))
            for path in ways:
                try:
                    _add(app, name="out", folder=path)
                except ConfigError as e:
                    assert "history.archive.allowed_folders" in str(e) and inside in str(e), e
                else:
                    raise AssertionError(f"{path} taken")
            got = app.loop.run_until_complete(arch.test(types.SimpleNamespace(
                **{**vars(dest), "folder": outside})))
            assert not got["ok"] and "allowed_folders" in got["detail"], got
            # localized test() refusal in Turkish UI (contextvars preserved into blocking())
            from ser2netweb import i18n
            tok = i18n.set_language("tr")
            try:
                got_tr = app.loop.run_until_complete(arch.test(types.SimpleNamespace(
                    **{**vars(dest), "folder": outside})))
            finally:
                i18n.reset(tok)
            assert not got_tr["ok"] and "allowed_folders" in got_tr["detail"] \
                and got_tr["detail"] != got["detail"], (got_tr, got)
            # inside: taken, and its round goes
            ok = _add(app, name="in", folder=os.path.join(inside, "deeper", "nas2"))
            assert app.loop.run_until_complete(arch.round(dest.id)) is True
            assert _numbers(os.path.join(inside, "nas"))[1], "sent"
            # the list changed (as config.json would): the saved destination's round fails
            # with the reason, nothing written there
            app.state.config.history.archive.allowed_folders = [outside]
            _traffic(app, MKEY, 10, seed=3)
            before = _numbers(os.path.join(inside, "nas"))[1]
            assert app.loop.run_until_complete(arch.round(dest.id)) is False
            st = arch.status(dest.id)
            assert "allowed_folders" in (st.get("error") or ""), st
            assert _numbers(os.path.join(inside, "nas"))[1] == before
            # a write is checked again: the destination's folder a link that now leads out;
            # nested subdirectories must NOT be created outside the allow list either (#228)
            conn = arch._open(ok)
            conn.allowed = ([inside], "history.archive.allowed_folders")
            link = os.path.join(app.tmp, "moved")
            if _symlink(outside, link):
                conn.dest = types.SimpleNamespace(**{**vars(ok), "folder": link})
                try:
                    app.loop.run_until_complete(conn.put(b"x", "2026/12/a.log"))
                except UploadError as e:
                    assert "allowed_folders" in str(e), e
                else:
                    raise AssertionError("written through a link outside the list")
                assert os.listdir(outside) == [], os.listdir(outside)
                # _remove() also refuses paths outside the allow list
                bait = os.path.join(outside, "keep.tmp")
                with open(bait, "wb") as fh:
                    fh.write(b"keep")
                try:
                    conn._remove("keep.tmp")
                except UploadError as e:
                    assert "allowed_folders" in str(e), e
                else:
                    raise AssertionError("_remove acted outside allow list")
                assert os.path.exists(bait)
                os.remove(bait)
            # empty allow list survives save/reload and refuses every folder
            app.state.config.history.archive.allowed_folders = []
            app.loop.run_until_complete(app.state.write_config())
            with open(app.state.store.path, encoding="utf-8") as fh:
                reloaded = AppConfig.from_dict(json.load(fh))
            assert reloaded.history.archive.allowed_folders == [], reloaded.history.archive
            try:
                _add(app, name="empty-deny", folder=os.path.join(inside, "nope"))
            except ConfigError as e:
                assert "history.archive.allowed_folders" in str(e), e
            else:
                raise AssertionError("empty allow list allowed a folder")
            # the web UI's saves keep the list; the environment wins over it
            app.state.config.history.archive.allowed_folders = [inside]
            app.loop.run_until_complete(arch.save_destination({"schedule": "daily"}, ok.id))
            with open(app.state.store.path, encoding="utf-8") as fh:
                saved = json.load(fh)
            assert saved["history"]["archive"]["allowed_folders"] == [inside], saved["history"]
            os.environ["SER2NETWEB_ARCHIVE_FOLDERS"] = outside
            try:
                try:
                    _add(app, name="env", folder=os.path.join(inside, "x"))
                except ConfigError as e:
                    assert "SER2NETWEB_ARCHIVE_FOLDERS" in str(e), e
                else:
                    raise AssertionError("the environment's list not used")
            finally:
                del os.environ["SER2NETWEB_ARCHIVE_FOLDERS"]
            _stop(app)
    finally:
        for name, value in zip(("SER2NETWEB_ARCHIVE_FOLDERS", "SER2NET_ARCHIVE_FOLDERS"), kept):
            if value is not None:
                os.environ[name] = value
    print("#228 allow list: compared resolved (links, .., Windows case, slashes, \\\\?\\, UNC); "
          "outside refused when saved, tested, at a round and at a write, with the reason; "
          "the environment wins; kept through the web UI's saves; unrestricted without it  OK")


def test_host_key_change_needs_secrets():
    """N11: a confirmed SFTP host key changed (or cleared) needs the password and keys
    typed again; the first confirmation does not."""
    with App(config()) as a:
        _start(a)
        arch = a.state.archive
        dest = a.loop.run_until_complete(arch.save_destination({
            "name": "s", "protocol": "sftp", "host": "sftp.example", "username": "u",
            "credentials": {"password": "pw-1"}}, user="admin"))
        k1 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
        k2 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJdD3ZLyqrIhhTQoxSbh9XLM3kBa9kPgj5yW5lEgQhrT"
        a.loop.run_until_complete(arch.pin_host_key(dest.id, k1))   # (the first: fine)
        for change in ({"host_key": k2}, {"host_key": ""}):
            try:
                a.loop.run_until_complete(arch.save_destination(change, dest.id))
            except ConfigError as e:
                assert "host key" in str(e), e
            else:
                raise AssertionError(f"{change}: the pin changed with the password kept")
        try:
            a.loop.run_until_complete(arch.pin_host_key(dest.id, k2))
        except ConfigError:
            pass
        else:
            raise AssertionError("re-pinned with the password kept")
        d = a.loop.run_until_complete(arch.save_destination(
            {"host_key": k2, "credentials": {"password": "pw-1"}}, dest.id))
        assert d.host_key == k2 and d.secret("password") == "pw-1"
        _stop(a)
    print("a confirmed host key changed: the secrets typed again  OK")


def test_no_import_at_start():
    """N3: nothing imports asyncssh or smbclient before a destination of theirs is used
    (the start, the status, a page): a standalone build loads no system library for
    them."""
    code = (
        "import sys, os, asyncio, json\n"
        "sys.path.insert(0, sys.argv[1]); sys.path.insert(0, os.path.join(sys.argv[1], 'tests'))\n"
        "from _asgi import App\n"
        "from ser2netweb.history.archive import protocols as P\n"
        "cfg = {'history': {'archive': {'destinations': [\n"
        "  {'id': 'aa00000000000001', 'name': 's', 'protocol': 'sftp', 'host': 'h',\n"
        "   'username': 'u'},\n"
        "  {'id': 'aa00000000000002', 'name': 'm', 'protocol': 'smb', 'host': 'h',\n"
        "   'folder': 'share', 'username': 'u', 'credentials': {'password': 'p'}}]}}}\n"
        "with App(cfg) as a:\n"
        "    a.loop.run_until_complete(a.state.history.start())\n"
        "    a.loop.run_until_complete(a.state.archive.start())\n"
        "    for d in a.state.config.history.archive.destinations:\n"
        "        a.state.archive.status(d.id)\n"
        "    [P.unavailable(p) for p in P.PROTOCOLS]\n"
        "    a.loop.run_until_complete(a.state.archive._check({}, True))\n"
        "    print(json.dumps(sorted(m for m in ('asyncssh', 'smbclient', 'smbprotocol')\n"
        "                            if m in sys.modules)))\n"
        "    a.loop.run_until_complete(a.state.archive.close())\n"
        "    a.loop.run_until_complete(a.state.history.close())\n")
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
    r = subprocess.run([sys.executable, "-c", code, root], capture_output=True, text=True,
                       timeout=300)
    assert r.returncode == 0, r.stderr[-1500:]
    loaded = json.loads(r.stdout.strip().splitlines()[-1])
    assert loaded == [], loaded
    from ser2netweb.history.archive import protocols as P
    gone = P.unavailable("sftp") if "asyncssh" not in sys.modules else None
    assert gone is None or "asyncssh" in str(gone)
    print("no optional package imported at the start, by the status or a page  OK")


def test_windows_folder_rule():
    """N7: on Windows a folder destination takes only a drive's path without "authenticate
    as the service account" (a UNC path, \\\\?\\UNC\\…, \\\\?\\C:\\… sign in elsewhere as
    this computer, or name a server). The rule is the same on every Python, whatever this
    system: ntpath.isabs, whose answer changed (3.10: a share's root \\\\nas\\share is no
    full path; 3.11, 3.12: \\x and /x are one), is not asked, so the Linux runs of each
    Python check the Windows answers too."""
    import ntpath
    from ser2netweb.config import archive_folder_problem as fp

    def asked(*_a):
        raise AssertionError("ntpath.isabs asked: its answer depends on the Python version")

    drive = ("D:\\archive", "d:/archive", "C:\\", "z:/a b/ç")
    unc = ("\\\\nas\\share", "\\\\nas\\share\\", "\\\\nas\\share\\x", "//nas/share",
           "//nas/share/x", "\\\\nas/share", "\\\\?\\UNC\\nas\\share", "\\\\.\\UNC\\nas\\share",
           "\\\\?\\C:\\x", "\\\\192.168.1.5\\arch")
    none = ("", "relative\\x", "x", "\\x", "/x", "/mnt/archive", "C:x", "C:", "\\\\nas",
            "\\\\nas\\", "\\\\\\nas\\share", "\\??\\UNC\\nas\\share", "\\??\\C:\\x")
    real = ntpath.isabs
    ntpath.isabs = asked
    try:
        for path in drive:
            assert fp(path, False, windows=True) is None, path
            assert fp(path, True, windows=True) is None, path
        for path in unc:
            assert "service account" in (fp(path, False, windows=True) or ""), path
            assert fp(path, True, windows=True) is None, path
        for path in none:
            for tick in (False, True):
                assert "full path" in (fp(path, tick, windows=True) or ""), (path, tick)
        assert fp("/mnt/archive", False, windows=False) is None
        assert fp("//nas/share", False, windows=False) is None, "POSIX: just a path"
        for path in ("C:\\x", "\\\\nas\\share", "relative", ""):
            assert "full path" in (fp(path, False, windows=False) or ""), path
    finally:
        ntpath.isabs = real
    print("Windows: only a drive's path without the service-account tick; a share's root, "
          "UNC and \\\\?\\ paths with it; \\x, /x, C:x, \\??\\ none; the same on every Python  OK")


def test_retry_rounds():
    """T2 / T11: a back-off that is over starts its own round (a failing destination, a
    failing line), whatever the schedule; the deadlines run on monotonic time (a clock set
    back does not hold them up)."""
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 20)
        a.state.history.line(BKEY).event("bus-state", state="error-active")
        a.state.history.store(BKEY).flush().result(timeout=60)
        arch = a.state.archive
        started = []
        real_run = arch._run

        async def recording(dest_id, reasons):
            started.append((dest_id, list(reasons)))
            await real_run(dest_id, reasons)

        arch._run = recording
        blocked = os.path.join(a.tmp, "a-file")
        with open(blocked, "w") as fh:
            fh.write("x")
        real_now = am._now
        am._now = lambda: real_now() - 86400   # (the clock is set back a day)
        try:
            dest = _add(a, lines=[MKEY], folder=os.path.join(blocked, "sub"),
                        schedule="daily")
            assert a.loop.run_until_complete(arch.round(dest.id)) is False
        finally:
            am._now = real_now
        st = arch._st(dest.id)
        assert st["state"] == "failing" and st["retry"], st
        assert abs(st["retry_at"] - am._mono() - am.backoff(1)) < 5, "monotonic deadline"
        due = {dest.id: float("inf")}
        a.loop.run_until_complete(arch._check(due, False))
        assert not started, "within its back-off: nothing"
        st["retry_at"] = am._mono() - 1   # (its back-off is over)
        a.loop.run_until_complete(arch._check(due, False))
        assert started and "retry" in started[-1][1], started
        a.loop.run_until_complete(arch._workers.get(dest.id) or asyncio.sleep(0))
        # a failing line of a partial destination: its own retry round
        started.clear()
        out = os.path.join(a.tmp, "archive")
        os.makedirs(out)
        with open(os.path.join(out, "PLC_1"), "w") as fh:
            fh.write("x")
        d2 = _add(a, name="two", template="{line}/{seq}.{ext}", schedule="daily")
        assert a.loop.run_until_complete(arch.round(d2.id)) is False
        assert arch.status(d2.id)["state"] == "partial"
        due[d2.id] = float("inf")
        a.loop.run_until_complete(arch._check(due, False))
        assert not [x for x in started if x[0] == d2.id], "the line still waits"
        arch._st(d2.id)["line_errors"][MKEY]["retry_at"] = am._mono() - 1
        os.remove(os.path.join(out, "PLC_1"))
        a.loop.run_until_complete(arch._check(due, False))
        assert [x for x in started if x[0] == d2.id and "retry" in x[1]], started
        a.loop.run_until_complete(arch._workers.get(d2.id) or asyncio.sleep(0))
        assert arch.status(d2.id)["state"] == "ok", arch.status(d2.id)
        del arch._run
        _stop(a)
    print("a back-off that is over starts its own round (destination, line); monotonic "
          "deadlines  OK")


def test_damaged_block_passed_over():
    """T4: a block the history can't read stops neither the line nor the records before it:
    they go, the damaged block's records are said (the next file, the status), the rest
    after it goes on."""
    from ser2netweb.history import reader as hr_mod
    with App(config(history={"default_mb": 100, "lines": {MKEY: {"mb": 1}}})) as a:
        _start(a)
        arch = a.state.archive
        _traffic(a, MKEY, 6000, size=60)
        reader = a.state.history.reader(MKEY)
        infos = [i for i in reader.segments() if i.blocks]
        closed = [i for i in infos if i.closed]
        assert closed and len(closed[0].blocks) >= 3, [len(i.blocks) for i in infos]
        victim = closed[0]
        ref = victim.blocks[len(victim.blocks) // 2]
        path = os.path.join(a.state.history.folder, MKEY, victim.name)
        with open(path, "r+b") as fh:   # (one flipped byte in a block's compressed data)
            fh.seek(ref.offset + 40)
            b = fh.read(1)
            fh.seek(ref.offset + 40)
            fh.write(bytes([b[0] ^ 0xFF]))
        hr_mod._CACHE.drop(reader._token)   # (what was read before the byte flipped)
        dest = _add(a, lines=[MKEY], format="text", gzip=False,
                    template="{line}/{seq}.{ext}")
        assert a.loop.run_until_complete(arch.round(dest.id)) is True, arch.status(dest.id)
        st = arch.status(dest.id)
        assert st["state"] == "ok" and st["damaged"] == ref.nrec, st
        assert st["lines"][MKEY]["no"] == _all_numbers(a, MKEY)[-1] or \
            st["lines"][MKEY]["no"] >= infos[-1].blocks[-1].last_no - 5, st["lines"]
        out = os.path.join(a.tmp, "archive", "PLC_1")
        files = sorted(os.listdir(out))
        logs = [f for f in files if f.endswith(".log")]
        assert len(logs) >= 2, files
        later = open(os.path.join(out, logs[1]), encoding="utf-8").read()
        assert f"records {ref.first_no}-{ref.last_no}" in later and "can't be read" in later, \
            later[:400]
        side = open(os.path.join(out, logs[1] + ".sha256"), encoding="utf-8").read()
        assert "can't be read" in side, side
        assert any("can't be read" in x for x in a.lines)
        _stop(a)
    print("a damaged block: the records before and after it go, its records said  OK")


def test_backup_when_lines_fail_and_snapshots():
    """T5: the configuration backup goes when every line fails; T15: a range that holds a
    snapshot alone makes no file; T10: a line taken off a destination drops its error."""
    if not need("cryptography", what="encrypted configuration backups"):
        return
    real_n = crypto.LOG2_N
    crypto.LOG2_N = 10
    try:
        with App(config()) as a:
            _start(a)
            _traffic(a, MKEY, 20)
            a.state.history.line(BKEY).event("bus-state", state="error-active")
            a.state.history.store(BKEY).flush().result(timeout=60)
            arch = a.state.archive
            a.loop.run_until_complete(arch.set_passphrase("backup passphrase 1"))
            out = os.path.join(a.tmp, "archive")
            os.makedirs(out)
            with open(os.path.join(out, "PLC_1"), "w") as fh:
                fh.write("x")
            dest = _add(a, lines=[MKEY], backups=True, template="{line}/{seq}.{ext}")
            assert a.loop.run_until_complete(arch.round(dest.id)) is False
            st = arch.status(dest.id)
            assert st["state"] == "failing" and st["backup_at"], st
            encs = [n for _d, _s, ns in os.walk(out) for n in ns if n.endswith(".json.enc")]
            assert len(encs) == 1, encs
            # T10: the failing line taken off (the bus only now): its error goes
            d2 = _add(a, name="two", folder=os.path.join(a.tmp, "two"),
                      template="{line}/{seq}.{ext}")
            os.makedirs(os.path.join(a.tmp, "two"))
            with open(os.path.join(a.tmp, "two", "PLC_1"), "w") as fh:
                fh.write("x")
            assert a.loop.run_until_complete(arch.round(d2.id)) is False
            assert arch.status(d2.id)["state"] == "partial"
            a.loop.run_until_complete(arch.save_destination({"lines": [BKEY]}, d2.id))
            assert MKEY not in arch.status(d2.id)["line_errors"]
            assert a.loop.run_until_complete(arch.round(d2.id, ["asked"])) is True
            assert arch.status(d2.id)["state"] == "ok", arch.status(d2.id)
            # T15: a snapshot alone is no file
            reader = a.state.history.reader(MKEY)
            snaps = [ev.no for ev in reader.iter_events(types=["snapshot"])]
            if snaps:
                p = am.Plan(after=snaps[-1] - 1, upto=snaps[-1], missed=None, seqs=None,
                            more=False)
                made = arch._make(reader, MKEY, "PLC 1", "jsonl", False, p, None,
                                  dest)
                os.remove(made.path)
                assert made.count == 0, made
            _stop(a)
    finally:
        crypto.LOG2_N = real_n
    print("the configuration backup goes when every line fails; a snapshot alone makes no "
          "file; a line taken off drops its error  OK")


def test_broken_transfer_leaves_no_part():
    """T9: a transfer that broke off leaves its temporary file only until the next round
    (which may give the file another name): then it goes."""
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 30)
        dest = _add(a, lines=[MKEY])
        arch = a.state.archive
        real_write = FolderDestination._write

        def broken(self, src, path):
            full = self._path(path)
            with open(full, "wb") as fh:
                fh.write(b"half")
            raise ConnectionResetError("the link went")

        FolderDestination._write = broken
        try:
            assert a.loop.run_until_complete(arch.round(dest.id)) is False
        finally:
            FolderDestination._write = real_write
        out = os.path.join(a.tmp, "archive")
        parts = [n for _d, _s, ns in os.walk(out) for n in ns if n.endswith(".part")]
        assert len(parts) == 1, parts
        _traffic(a, MKEY, 10, seed=5)   # (the next file holds more: another name)
        assert a.loop.run_until_complete(arch.round(dest.id, ["asked"])) is True
        parts = [n for _d, _s, ns in os.walk(out) for n in ns if n.endswith(".part")]
        assert not parts, parts
        _stop(a)
    print("a broken transfer's temporary file goes at the next round  OK")


def test_finish_intent_checks_digest():
    """T16: a file in place with the size of the intent but another SHA-256 (S3 tells it)
    is not taken as ours: made again."""
    async def run():
        arch = am.ArchiveManager(types.SimpleNamespace(
            data_dir=tempfile.gettempdir(), log=lambda *a: None))
        arch._save = lambda: asyncio.sleep(0)

        class Told(_Recorder):
            async def size(self, path):
                return 4

            async def digest(self, path):
                return "ff" * 32

        intent = {"path": "a/b.log", "upto": 9, "seq": 1, "size": 4, "sha256": "aa" * 32,
                  "gen": 1, "sidecar": "x"}
        arch._marks["d"] = {"lines": {"k": {"no": 3, "intent": intent}}}
        dest = types.SimpleNamespace(id="d", name="d")
        done = await arch._finish_intent(dest, Told(), "k",
                                         arch._marks["d"]["lines"]["k"], 1, [])
        assert done is False and "intent" not in arch._marks["d"]["lines"]["k"]
        assert arch._marks["d"]["lines"]["k"]["no"] == 3, "the watermark stays"
    asyncio.run(run())
    print("an intent's file with another SHA-256 is made again  OK")


def test_transient_read_error_is_retried():
    """F1: a read error that may go by (EMFILE, a file another program holds) is no damage:
    the line is tried again later, the block is not passed over; a block whose bytes are
    wrong once but read fine again is not passed over either."""
    import errno
    from ser2netweb.history import reader as hr
    from ser2netweb.history.records import FormatError
    for kind in ("io", "format-once"):
        with App(config()) as a:
            _start(a)
            arch = a.state.archive
            _traffic(a, MKEY, 300, size=60)
            dest = _add(a, lines=[MKEY])
            assert a.loop.run_until_complete(arch.round(dest.id)) is True
            before = arch.status(dest.id)["lines"][MKEY]["no"]
            _traffic(a, MKEY, 300, size=60, seed=7)
            real = hr.HistoryReader._raw
            hit = []

            def flaky(self, info, ref):
                if not hit and ref.first_no == before + 1:
                    hit.append(ref.first_no)
                    if kind == "io":
                        raise OSError(errno.EMFILE, "Too many open files")
                    raise FormatError("the block's checksum is wrong (once)")
                return real(self, info, ref)

            hr.HistoryReader._raw = flaky
            try:
                assert a.loop.run_until_complete(arch.round(dest.id)) is False
            finally:
                hr.HistoryReader._raw = real
            st = arch.status(dest.id)
            assert hit and st["lines"][MKEY]["no"] == before, (kind, st["lines"])
            assert "tried again later" in st["error"] and not st["damaged"], (kind, st)
            assert a.loop.run_until_complete(arch.round(dest.id, ["asked"])) is True
            nos, _files = _numbers(os.path.join(a.tmp, "archive"))
            assert sorted(set(nos)) == _all_numbers(a, MKEY), kind
            assert not arch.status(dest.id)["damaged"]
            _stop(a)
    print("a read error that may go by, or a block that reads fine again: tried again "
          "later, never passed over  OK")


def test_dropped_while_waiting():
    """F2: a segment the line drops while the file waits for the make thread is said as
    missed (count, the file and its .sha256, a GAP note in the line), never claimed; L6: the
    disk room is reserved in the make thread, when the build starts."""
    import threading as _th
    with App(config(history={"default_mb": 100, "lines": {MKEY: {"mb": 1}}})) as a:
        _start(a)
        arch = a.state.archive
        _traffic(a, MKEY, 6000, size=60)
        reader = a.state.history.reader(MKEY)
        infos = [i for i in reader.segments() if i.blocks]
        first_seg = (infos[0].blocks[0].first_no, infos[0].blocks[-1].last_no)
        dest = _add(a, lines=[MKEY], format="jsonl")
        real_make, real_reserve = arch._make, arch._reserve
        dropped, reserved_in = [], []

        def queued(*args, **kw):
            if not dropped:   # (the disk ran low while the file waited)
                dropped.append(a.state.history.store(MKEY)._drop_for_room())
            return real_make(*args, **kw)

        def reserve(*args, **kw):
            reserved_in.append(_th.current_thread().name)
            return real_reserve(*args, **kw)

        arch._make, arch._reserve = queued, reserve
        try:
            assert a.loop.run_until_complete(arch.round(dest.id, ["asked"])) is True
        finally:
            del arch._make, arch._reserve
        assert dropped == [True], dropped
        assert reserved_in and all(n.startswith("history-archive-make") for n in reserved_in), \
            reserved_in
        st = arch.status(dest.id)
        n = first_seg[1] - first_seg[0] + 1
        assert st["missed"] >= n, (st["missed"], n)
        out = os.path.join(a.tmp, "archive")
        sides = "".join(open(os.path.join(d, f), encoding="utf-8").read()
                        for d, _s, fs in os.walk(out) for f in fs if f.endswith(".sha256"))
        assert f"not archived: records {first_seg[0]}-" in sides, sides[:600]
        assert f"# records {first_seg[0]}-" not in sides, "never claimed"
        assert any("dropped records" in x for x in a.lines)
        _stop(a)
    print("a segment dropped while the file waited: missed, said, never claimed; room "
          "reserved when the build starts  OK")


def test_notify_backoff_and_restart():
    """L4: archive_failing at the 3rd failure in a row, then at most once a day; L5: a
    pending retry (of the destination, of a line) survives a restart."""
    holder = {}
    real_mono = am._mono
    t = [1000.0]
    am._mono = lambda: t[0]
    try:
        said = []
        for failures in range(1, 60):   # (a destination tried every 30 minutes for a day)
            t[0] += 1800
            said.append(am.ArchiveManager._time_to_say(holder, failures))
        assert said.count(True) == 2 and said.index(True) == 2, said
        assert am.ArchiveManager._time_to_say({}, 1, at_once=True)
    finally:
        am._mono = real_mono
    with App(config()) as a:
        _start(a)
        _traffic(a, MKEY, 20)
        a.state.history.line(BKEY).event("bus-state", state="error-active")
        a.state.history.store(BKEY).flush().result(timeout=60)
        arch = a.state.archive
        blocked = os.path.join(a.tmp, "a-file")
        with open(blocked, "w") as fh:
            fh.write("x")
        dest = _add(a, folder=os.path.join(blocked, "sub"), schedule="daily")
        assert a.loop.run_until_complete(arch.round(dest.id)) is False
        out = os.path.join(a.tmp, "archive")
        os.makedirs(out)
        with open(os.path.join(out, "PLC_1"), "w") as fh:
            fh.write("x")
        d2 = _add(a, name="two", template="{line}/{seq}.{ext}", schedule="daily")
        assert a.loop.run_until_complete(arch.round(d2.id)) is False
        a.loop.run_until_complete(arch.close())
        fresh = am.ArchiveManager(a.state)
        a.state.archive = fresh
        a.loop.run_until_complete(fresh.start())
        st = fresh._st(dest.id)
        assert st["failures"] == 1 and st["retry"] and st["state"] == "failing", st
        assert st["retry_at"] <= am._mono() + am.backoff(1) + 1, st
        line = fresh._st(d2.id)["line_errors"][MKEY]
        assert line["failures"] == 1 and line["retry_at"] <= am._mono() + am.backoff(1) + 1
        assert fresh.status(d2.id)["line_next_try"][MKEY]
        _stop(a)
    print("archive_failing at the 3rd failure, then once a day; a pending retry survives a "
          "restart  OK")


def test_draft_secret_refused():
    """L1: a backup_secret of an earlier draft (the same field names, another derivation)
    is refused: dropped at load with a word, the passphrase to be set again."""
    if not need("cryptography", what="encrypted configuration backups"):
        return
    secret = crypto.derive("correct horse battery", log2_n=10)
    draft = {k: v for k, v in secret.items() if k != "v"}
    assert "earlier draft" in (crypto.secret_problem(draft) or "")
    assert crypto.secret_problem(secret) is None
    with App(config(history={"archive": {"backup_secret": draft}})) as a:
        assert not a.state.config.history.archive.backup_secret
        assert any("backup_secret" in n for n in a.state.config.load_notes), \
            a.state.config.load_notes
    print("a draft's backup key: refused, set the passphrase again  OK")


class _SmallDisk:
    """A disk of `total` bytes holding the data folder (as tests can't mount one): free is
    total less what the folder holds; every other path keeps the real disk. Notes the
    least free space seen."""

    def __init__(self, folder, total):
        from ser2netweb import storage
        self.storage, self.folder, self.total = storage, os.path.abspath(folder), total
        self.real = storage.space
        self.least = total

    def used(self):
        n = 0
        for d, _s, names in os.walk(self.folder):
            for name in names:
                try:
                    n += os.lstat(os.path.join(d, name)).st_size
                except OSError:
                    pass
        return n

    def space(self, path):
        if not os.path.abspath(path).startswith(self.folder):
            return self.real(path)
        free = self.total - self.used()
        self.least = min(self.least, free)
        return free, self.total

    def __enter__(self):
        self.storage.space = self.space
        return self

    def __exit__(self, *_exc):
        self.storage.space = self.real


def test_small_disk_floor():
    """H1 / H3 of the combined reviews: once the histories fill the disk, the history
    keeps a headroom of its own above the shared floor (storage.history_floor), so the
    archive still makes its files there (its room measured against the shared floor),
    traces never pause for the history, the archive's files never make the history delete
    records; records a destination had not got that the floor drops are counted ("missed",
    the metric) and said (archive_behind) at the next check, which also starts a round
    (disk_low); a raw destination with only an open segment says it waits for it; the
    log says segment deletions at most once a minute. (The reviews' reproducer: 4 lines of
    100 MB on a 400 MB disk; here 2 lines of 30 MB on a 64 MB one.)"""
    from ser2netweb import storage
    total = 64 * 1024 * 1024
    assert storage.floor(total) == 16 * 1024 * 1024
    assert storage.history_floor(total) == 24 * 1024 * 1024, "a headroom of an eighth"
    assert storage.history_floor(400 * 1024 * 1024) == 150 * 1024 * 1024
    big = 32 * 1024 ** 3
    assert storage.history_floor(big) == storage.floor(big) + storage.HISTORY_HEADROOM_MAX
    ids = ("a00000000011", "a00000000012")
    keys = [f"m-{m}" for m in ids]
    cfg = {"instance_id": "4157000000000009", "admin_ui": {"node_name": "small"},
           "history": {"default_mb": 30},
           "mappings": [{"id": m, "name": f"L{i}", "enabled": False,
                         "serial": {"port": f"/dev/ttyS-small{i}"},
                         "network": {"port": 47310 + i}}   # fixed port: never started (disabled)
                        for i, m in enumerate(ids)]}
    with tempfile.TemporaryDirectory() as out_root, App(cfg) as a, \
            _SmallDisk(a.tmp, total) as disk:
        _start(a)
        notes = _Notes()
        a.state.notifier = notes
        arch = a.state.archive
        text = _add(a, name="text", folder=os.path.join(out_root, "text"), format="jsonl")
        raw = _add(a, name="raw", folder=os.path.join(out_root, "raw"), format="raw",
                   gzip=False)
        rng = random.Random(7)

        def write(megabytes):
            for key in keys:
                line = a.state.history.line(key)
                for _ in range(megabytes * 256):
                    line.from_device(rng.randbytes(4096))
                a.state.history.store(key).flush().result(timeout=120)

        write(1)
        assert a.loop.run_until_complete(arch.round(text.id)) is True
        assert a.loop.run_until_complete(arch.round(raw.id)) is True
        st = arch.status(raw.id)
        assert st["state"] == "waiting" and st["waiting"] == [] or st["state"] in (
            "ok", "waiting"), st   # (the watcher fills "waiting"; the round itself is ok)
        a.loop.run_until_complete(arch._check({text.id: float("inf"),
                                              raw.id: float("inf")}, False))
        for task in list(arch._workers.values()):
            a.loop.run_until_complete(task)
        st = arch.status(raw.id)
        assert st["state"] == "waiting" and sorted(st["waiting"]) == keys, st
        # the histories fill the disk to their floor and go on (the oldest segments go)
        for _ in range(14):
            write(4)
        first = [next(i.blocks[0].first_no for i in a.state.history.reader(k).segments()
                      if i.blocks) for k in keys]
        assert all(f > 1 for f in first), ("segments dropped for room", first)
        free = total - disk.used()
        assert disk.least >= storage.floor(total), "traces never pause for the history"
        assert free >= storage.history_floor(total) - 2 * 1024 * 1024, free
        drop_lines = [x for x in a.lines if "deleted, the disk is almost full" in x]
        assert 1 <= len(drop_lines) <= 2, drop_lines   # (at most one a minute)
        # the next check: what the text destination had not got is counted and said, and
        # a round starts at once (the oldest segments are at risk at the floor)
        arch.wake()
        started = []
        real_run = arch._run

        async def recording(dest_id, reasons):
            started.append((dest_id, list(reasons)))
            await real_run(dest_id, reasons)

        arch._run = recording
        a.loop.run_until_complete(arch._check({text.id: float("inf"),
                                              raw.id: float("inf")}, False))
        for task in list(arch._workers.values()):
            a.loop.run_until_complete(task)
        del arch._run
        st = arch.status(text.id)
        assert st["missed"] > 0, st
        behind = [x for x in notes.sent if x[0] == "archive_behind" and x[1].startswith(
            text.id) and "dropped" in x[3]]
        assert behind, notes.sent
        assert any(d == text.id and "behind" in r for d, r in started), started
        # every round works at the floor: the room is measured against the shared floor
        for dest in (text, raw):
            assert a.loop.run_until_complete(arch.round(dest.id, ["asked"])) is True, \
                arch.status(dest.id)
            assert arch.status(dest.id)["state"] in ("ok", "waiting"), arch.status(dest.id)
        assert os.listdir(os.path.join(out_root, "raw")), "raw segments sent"
        assert disk.least >= storage.floor(total), "the archive's files kept the floor too"
        assert not os.listdir(arch.tmp)
        _stop(a)
    print("a full disk: the history keeps its own headroom above the shared floor, the "
          "archive works there, drops before upload counted and said (archive_behind), a "
          "round started; raw waits for its segment; deletions logged once a minute  OK")


def test_disk_full_and_live_deleted_lines():
    """Review B L1 / L5: a write that finds the disk full (another program filled it) pauses
    the line as low on space, so its retry makes room from the history's own oldest
    segments first; a line deleted live but still in the saved default keeps a segment at
    the floor and its settings entry when its history is deleted."""
    import errno
    with App(config(history={"lines": {MKEY: {"mb": 7}}})) as a:
        _start(a)
        _traffic(a, MKEY, 50)
        st = a.state.history.store(MKEY)
        st._failed(OSError(errno.ENOSPC, "No space left on device"))
        assert st._paused == "disk-low" and st._low_space, (st._paused, st._low_space)
        # deleted live (the default still has it): it exists for the floor and its settings
        a.state.config.mappings = []
        assert MKEY not in a.state.history.present()
        folder = os.path.join(a.state.history.folder, MKEY)
        assert (folder, True) in a.state.history._dormant(), a.state.history._dormant()
        a.loop.run_until_complete(a.state.history.close())
        a.loop.run_until_complete(a.state.history.start())
        a.loop.run_until_complete(a.state.history.delete(MKEY, user="admin"))
        assert a.state.config.history.lines.get(MKEY) == {"mb": 7}, \
            "its settings stay while the default has the line"
        _stop(a)
    print("a full disk pauses as low on space (room made first); a line deleted live keeps "
          "a segment and its settings until the deletion is saved  OK")


if __name__ == "__main__":
    test_template()
    test_crypto()
    test_sigv4()
    test_plan_and_schedule()
    test_temp_and_rename()
    test_config_section()
    test_folder_round_and_restart()
    test_formats_and_can()
    test_raw_format()
    test_half_trigger_behind_and_missed()
    test_missed_kept_over_a_restart()
    test_command_help()
    test_missed_file_failures_and_pruning()
    test_failing_and_backoff()
    test_backup()
    test_history_restart()
    test_output_cap_and_disk_room()
    test_line_isolation()
    test_lost_answer_no_duplicate()
    test_cancel()
    test_export_error_keeps_watermark()
    test_own_threads()
    test_blf_records_cap()
    test_restart_after_lost_answer()
    test_damaged_manifest_same_history()
    test_intent_names_the_file_tried()
    test_clock_back_and_room()
    test_folder_links_and_leftovers()
    test_allowed_folders()
    test_host_key_change_needs_secrets()
    test_no_import_at_start()
    test_windows_folder_rule()
    test_retry_rounds()
    test_damaged_block_passed_over()
    test_backup_when_lines_fail_and_snapshots()
    test_broken_transfer_leaves_no_part()
    test_finish_intent_checks_digest()
    test_transient_read_error_is_retried()
    test_dropped_while_waiting()
    test_notify_backoff_and_restart()
    test_draft_secret_refused()
    test_small_disk_floor()
    test_disk_full_and_live_deleted_lines()
    print("\nPASS: the traffic history's archive destinations")
