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

Run: python3 tests/test_history_archive.py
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
import types

from _asgi import App
from _optional import need

from ser2netweb.config import ConfigError
from ser2netweb.history.archive import crypto, manager as am, sigv4, template
from ser2netweb.history.archive.protocols import (Destination, FolderDestination, UploadError,
                                                  temp_name)

MID, BID = "a00000000001", "b00000000001"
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
            assert local == "2026-12-14_075807_225807", local
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
    print("template: fields, safe names, folders, time zones, refusals, -n  OK")


# ---------------------------------------------------------------------------- crypto
def test_crypto():
    if not need("cryptography", what="encrypted configuration backups"):
        return
    secret = crypto.derive("correct horse battery", log2_n=10)
    assert crypto.secret_problem(secret) is None and len(bytes.fromhex(secret["key"])) == 32
    data = json.dumps({"secret_key": "x" * 64, "users": []}).encode()
    blob = crypto.encrypt(data, secret)
    assert blob.startswith(crypto.MAGIC) and data not in blob
    assert crypto.encrypt(data, secret) != blob, "a new nonce each time"
    assert crypto.decrypt(blob, "correct horse battery") == data
    for bad_pass, bad_blob, word in (("wrong passphrase!", blob, "wrong passphrase"),
                                     ("correct horse battery",
                                      blob[:12] + bytes([blob[12] ^ 1]) + blob[13:], ""),
                                     ("correct horse battery", blob[:-1] + b"\x00", "wrong"),
                                     ("correct horse battery", b"not a backup", "not an")):
        try:
            crypto.decrypt(bad_blob, bad_pass)
        except crypto.DecryptError as e:
            assert word in str(e), e
        else:
            raise AssertionError("decrypted")
    assert crypto.passphrase_problem("short") and crypto.passphrase_problem(None)
    assert crypto.passphrase_problem("long enough passphrase") is None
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
        with open(pw, "w") as fh:
            fh.write("not the passphrase\n")
        assert crypto.main(["decrypt", enc, "--passphrase-file", pw, "--force"]) == 1
        assert crypto.main(["decrypt", os.path.join(tmp, "none")]) == 2
        # the command line, as a user runs it
        with open(pw, "w") as fh:
            fh.write("correct horse battery\n")
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        r = subprocess.run([sys.executable, os.path.join(root, "ser2netweb.py"), "backup",
                            "decrypt", enc, "-o", "-", "--passphrase-file", pw],
                           capture_output=True, timeout=120)
        assert r.returncode == 0 and r.stdout == data, (r.returncode, r.stderr[-500:])
    print("crypto: AES-256-GCM + scrypt round trip, refusals, ser2netweb backup decrypt  OK")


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
        dest = types.SimpleNamespace(protocol="folder", folder=os.path.join(tmp, "out"))
        d = FolderDestination(dest)
        await d.connect()
        src = os.path.join(tmp, "src")
        with open(src, "wb") as fh:
            fh.write(b"hello")
        seen = []
        real = os.rename

        def spy(a, b):
            seen.append((os.path.basename(a), os.path.basename(b)))
            return real(a, b)

        os.rename = spy
        try:
            await d.put(src, "x/y/file.log")
        finally:
            os.rename = real
        assert seen == [(".file.log.part", "file.log")], seen
        assert open(os.path.join(tmp, "out", "x", "y", "file.log"), "rb").read() == b"hello"
        assert not os.path.exists(os.path.join(tmp, "out", "x", "y", ".file.log.part"))
        assert await d.exists("x/y/file.log") and not await d.exists("x/y/other")
        try:
            await d.put(b"other", "x/y/file.log")
        except UploadError as e:
            assert "exists" in str(e)
        else:
            raise AssertionError("written over")
        assert open(os.path.join(tmp, "out", "x", "y", "file.log"), "rb").read() == b"hello"
        assert temp_name("a/b.log") == "a/.b.log.part" and temp_name("b") == ".b.part"
        assert "folder" in await FolderDestination(dest).check()

    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(run(tmp))
    print("put: a temporary name, then renamed; a taken name is never written over  OK")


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
        # nothing new: nothing sent
        assert a.loop.run_until_complete(fresh.round(dest.id)) is True
        assert len(_numbers(out)[1]) == 2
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
        assert MKEY not in arch.status(dest.id)["lines"], "the watermark did not move"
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
    crypto.derive.__defaults__ = (10, crypto.R, crypto.P, None)   # (fast in the test)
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
            assert crypto.decrypt(blob, "backup passphrase 1") == open(a.state.store.path,
                                                                       "rb").read()
            assert b"secret_key" not in blob
            side = open(encs[0] + ".sha256").read()
            assert side.startswith(hashlib.sha256(blob).hexdigest()) and "decrypt" in side
            assert a.loop.run_until_complete(arch.round(dest.id))
            assert len([1 for _d, _s, ns in os.walk(out) for n in ns
                        if n.endswith(".json.enc")]) == 1, "unchanged: not sent again"
            a.loop.run_until_complete(arch.save_destination({"schedule": "daily"}, dest.id))
            assert a.loop.run_until_complete(arch.round(dest.id))
            assert len([1 for _d, _s, ns in os.walk(out) for n in ns
                        if n.endswith(".json.enc")]) == 2, "config.json changed: sent"
            # removing the passphrase stops the backups everywhere
            a.loop.run_until_complete(arch.set_passphrase(None))
            assert not a.state.config.history.archive.backup_secret
            assert not a.state.config.history.archive.get(dest.id).backups
            _stop(a)
    finally:
        crypto.derive.__defaults__ = (real_n, crypto.R, crypto.P, None)
    print("configuration backups: only with the passphrase (only its key kept), encrypted, "
          "sent again when config.json changed  OK")


def test_config_section():
    from ser2netweb.config import AppConfig
    c = AppConfig.from_dict(config(history={"archive": {"destinations": [
        {"id": "00000000000000aa", "name": "ok", "protocol": "sftp", "host": "h",
         "credentials": {"password": "pw"}},
        {"name": "plain", "protocol": "ftp", "host": "h"},
        {"name": "bad template", "protocol": "folder", "folder": "/x", "template": "{nope}"},
        {"name": "backups", "protocol": "folder", "folder": "/x", "backups": True},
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
    print("config: history.archive read with notes, written only when there is one  OK")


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
    test_failing_and_backoff()
    test_backup()
    print("\nPASS: the traffic history's archive destinations")
