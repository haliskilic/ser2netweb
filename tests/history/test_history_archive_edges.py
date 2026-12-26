"""The edges of the traffic history archive (ser2netweb/history/archive/manager.py,
crypto.py, template.py) that tests/history/test_history_archive.py does not reach: refusals,
damaged state files, failures half way, and the decisions of the watcher, each on its own
(the manager's functions called directly, a folder destination and an in-memory one).

Checked:
  * template: a template that is no text, too long, a name that can't be cut to its room,
    a path too long, a time format strftime refuses, no file name at all;
  * crypto: keys of another kind, encrypt without a key, a header of an unknown kind, a
    file too large, a key that can't be derived, the session key left in place when the
    data is no config.json; `ser2netweb backup decrypt`: no cryptography, too large, not a
    backup, the passphrase from stdin / asked for / not given, an output that can't be
    written (no temporary file left), a damaged file next to it looked past;
  * the plan and watermark helpers on segments without blocks, a mark whose segment is
    gone, a damaged block before / after the range, a segment dropped while read;
  * destination_from: every wrong type said; save / delete / host key of an unknown
    destination; at most ARCHIVE_DESTINATIONS_MAX; a folder whose check fails is refused;
  * archive.json / archive-missed.json damaged or unwritable: said in the log, started
    afresh, nothing half written left; leftovers of a stop removed;
  * the watcher: a check that raises is logged and the watcher goes on; due times of a
    deleted destination dropped; a "segment" schedule's round when a segment closes; a
    config.json changed starts the backup; a line whose history can't be read;
  * a round: an unknown destination, every line in its own back-off, a backup that fails
    when the lines fail too, an error of no known kind, cancelled; .sha256 files that did
    not go up are sent at the next round (one there already is fine);
  * no free name after SUFFIX_MAX tries; a template whose name is too long fails the line;
  * the file being made: cancelled, a console encoding that is not one, nothing left of it;
  * the configuration backup: no config.json, no cryptography; Test connection on an
    unexpected error; the previews of a backup's name and with no line yet.

Run: python3 tests/history/test_history_archive_edges.py
"""
import asyncio
import codecs
import datetime
import io
import json
import os
import random
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._optional import need

from ser2netweb import config as cfgmod
from ser2netweb import storage
from ser2netweb.config import ConfigError
from ser2netweb.history import export as hx
from ser2netweb.history import records as R
from ser2netweb.history.archive import crypto, manager as am, template
from ser2netweb.history.archive.protocols import (Destination, FolderDestination,
                                                  HostKeyUnknown, NameTaken, UploadError)

MID, MID2 = "a00000000001", "a00000000002"
MKEY, MKEY2 = f"m-{MID}", f"m-{MID2}"
PASS = "correct horse battery"


def _raises(exc, fn, *args, word="", **kw):
    try:
        fn(*args, **kw)
    except exc as e:
        assert word in str(e), (word, str(e))
        return e
    raise AssertionError(f"{fn.__name__}{args!r} did not raise {exc.__name__}")


# ---------------------------------------------------------------------------- template
def test_template_refusals():
    raw = {"node": "n", "line": "L", "seq": 1, "ext": "log"}
    _raises(template.TemplateError, template.parse, 42, word="must be text")
    _raises(template.TemplateError, template.parse, "x" * (template.TEMPLATE_MAX + 1),
            word=str(template.TEMPLATE_MAX))
    assert template.problem("x" * (template.TEMPLATE_MAX + 1))
    # changes(): a template that is none never "changes"
    assert template.changes("{nope}") is False and template.changes("{a") is False
    assert template.changes("{seq}") is True and template.changes("{date:%H}") is True
    # fit(): no room for "~" and an end: the start of the text, in whole characters
    assert template.fit("abcdefgh", 2) == "ab"
    assert template.fit("üüü", 2) == "ü" and template.fit("üüü", 3) == "~ü", \
        "never half a character"
    assert template.fit("abc", 10) == "abc"
    # a template that gives no file name at all (only folders' separators and blanks)
    _raises(template.TemplateError, template.render, "/ / /", raw, 0,
            word="gives no file name")
    # a path longer than PATH_MAX bytes (4 folders of 240 bytes: CJK letters are 3 bytes)
    long = "/".join(["中" * 81] * 4)
    e = _raises(template.TemplateError, template.render, long, raw, 0,
                word=str(template.PATH_MAX))
    assert "longer than" in str(e)
    # ... while three of them fit (each folder cut to PART_MAX bytes, the name to NAME_MAX)
    path = template.render("/".join(["中" * 81] * 3), raw, 0)
    parts = path.split("/")
    assert [len(p.encode()) <= template.PART_MAX for p in parts] == [True] * 3, parts
    assert len(parts[-1].encode()) <= template.NAME_MAX and parts[-1].endswith(".log"), parts
    assert "~" in parts[0], "the middle cut out"
    # a time format strftime refuses: said as the template's, not a traceback (Windows' CRT
    # refuses %Q; on every system a time zone whose name can't be given for %Z)

    class BadZone(datetime.tzinfo):
        def utcoffset(self, dt):
            return datetime.timedelta(0)

        def dst(self, dt):
            return datetime.timedelta(0)

        def tzname(self, dt):
            raise ValueError("no name")

    _raises(template.TemplateError, template.render, "{date:%Z}/x", raw, 0, tz=BadZone(),
            word="is not a time format")
    got = template.preview("{date:%Z}/x", raw, 0, 0, tz=BadZone())
    assert got["path"] == "" and "%Z" in got["error"] and got["changes"] is False, got
    print("template: no text, too long, no room to cut, no file name, a path too long, a "
          "time format strftime refuses  OK")


# ---------------------------------------------------------------------------- crypto
def test_crypto_refusals():
    if not need("cryptography", what="encrypted configuration backups"):
        return
    secret = crypto.derive(PASS, log2_n=10)
    for bad, word in ((None, "not a backup key"), ({"kdf": "argon2"}, "not a backup key"),
                      ({**secret, "v": 3}, "earlier draft"),
                      ({k: v for k, v in secret.items() if k != "log2_n"}, "not a backup key"),
                      ({**secret, "r": "eight"}, "not a backup key"),
                      ({**secret, "salt": "zz"}, "not a backup key")):
        assert crypto.secret_problem(bad) and word in crypto.secret_problem(bad), (bad, word)
    _raises(ValueError, crypto.encrypt, b"{}", {**secret, "v": 3}, word="no backup key")
    blob = crypto.encrypt(b'{"a": 1}', secret, "4157000000000002", 10**18, 5)
    # a header whose kdf is another (a newer version's): refused before any key is derived
    other = blob[:8] + bytes([2]) + blob[9:]
    _raises(crypto.DecryptError, crypto.header_of, other, word="unknown kind")
    _raises(crypto.DecryptError, crypto.decrypt, other, PASS, word="unknown kind")
    # larger than any config.json: refused without reading on
    _raises(crypto.DecryptError, crypto.decrypt, b"\0" * (crypto.BACKUP_MAX + 1), PASS,
            word="too large")
    # a key that can't be derived (no memory for scrypt): a DecryptError, not a crash
    real = crypto._keys

    def no_memory(*_a):
        raise MemoryError("scrypt")

    crypto._keys = no_memory
    try:
        _raises(crypto.DecryptError, crypto.decrypt, blob, PASS, word="can't be derived")
    finally:
        crypto._keys = real
    assert crypto.decrypt(blob, PASS) == b'{"a": 1}'
    # the session key goes only out of a config.json: other data stays as it is
    for data in (b"\xff\xfe not text", b"[1, 2]", b'{"a": 1}', b"not json"):
        assert crypto.without_session_key(data) == data, data
    print("crypto: other keys, encrypt without a key, another kdf, too large, no memory for "
          "the key; the session key only out of a config.json  OK")


def _decrypt_main(argv, stdin=None):
    """crypto.main with its stderr caught: (exit code, what it said)."""
    err, real_err, real_in = io.StringIO(), sys.stderr, sys.stdin
    sys.stderr = err
    if stdin is not None:
        sys.stdin = io.StringIO(stdin)
    try:
        return crypto.main(argv), err.getvalue()
    finally:
        sys.stderr, sys.stdin = real_err, real_in


def test_decrypt_command_edges():
    if not need("cryptography", what="encrypted configuration backups"):
        return
    secret = crypto.derive(PASS, log2_n=10)
    data = json.dumps({"users": [], "x": 1}).encode()
    blob = crypto.encrypt(data, secret, "4157000000000002", 1_797_000_000 * 10**9, 3)
    with tempfile.TemporaryDirectory() as tmp:
        enc = os.path.join(tmp, "config-a.json.enc")
        with open(enc, "wb") as fh:
            fh.write(blob)
        # cryptography missing: exit 2, said
        real_missing = crypto.missing
        crypto.missing = lambda: "cryptography is not installed (pip install cryptography)"
        try:
            code, said = _decrypt_main(["decrypt", enc])
        finally:
            crypto.missing = real_missing
        assert code == 2 and "not installed" in said, (code, said)
        # a file larger than any backup: refused before it is read (a sparse file)
        big = os.path.join(tmp, "big.json.enc")
        with open(big, "wb") as fh:
            fh.truncate(crypto.BACKUP_MAX + 1)
        code, said = _decrypt_main(["decrypt", big])
        assert code == 1 and "too large" in said, (code, said)
        os.remove(big)
        # not a backup at all: exit 1, nothing written
        junk = os.path.join(tmp, "junk.json.enc")
        with open(junk, "wb") as fh:
            fh.write(b"PK\x03\x04 a zip file")
        code, said = _decrypt_main(["decrypt", junk])
        assert code == 1 and "not an encrypted" in said and \
            not os.path.exists(os.path.join(tmp, "junk.json")), (code, said)
        # the passphrase from the standard input; the junk file next to it is looked past
        code, said = _decrypt_main(["decrypt", enc, "-o", os.path.join(tmp, "in.json"),
                                    "--passphrase-file", "-"], stdin=PASS + "\r\n")
        assert code == 0 and "backup #3 of node 4157000000000002" in said, (code, said)
        assert "NOTE" not in said, said
        with open(os.path.join(tmp, "in.json"), "rb") as fh:
            assert fh.read() == data
        # asked for (getpass), and not given (Ctrl-D): exit 2, nothing written
        real_getpass = crypto.getpass.getpass
        crypto.getpass.getpass = lambda prompt="": PASS
        try:
            code, said = _decrypt_main(["decrypt", enc, "-o", os.path.join(tmp, "asked.json")])
            assert code == 0, (code, said)

            def eof(prompt=""):
                raise EOFError("end of input")

            crypto.getpass.getpass = eof
            code, said = _decrypt_main(["decrypt", enc, "-o", os.path.join(tmp, "eof.json")])
            assert code == 2 and "no passphrase" in said, (code, said)
            assert not os.path.exists(os.path.join(tmp, "eof.json"))
        finally:
            crypto.getpass.getpass = real_getpass
        # a passphrase file as Windows' tools write it: a byte order mark, UTF-16, CRLF
        pw = os.path.join(tmp, "pass.txt")
        for data_ in ((PASS + "\n").encode("utf-8-sig"), (PASS + "\r\n").encode("utf-16"),
                      codecs.BOM_UTF16_BE + (PASS + "\r\nmore").encode("utf-16-be"),
                      PASS.encode()):
            with open(pw, "wb") as fh:
                fh.write(data_)
            code, said = _decrypt_main(["decrypt", enc, "-o", os.path.join(tmp, "win.json"),
                                        "--force", "--passphrase-file", pw])
            assert code == 0, (code, data_[:4], said)
        with open(pw, "wb") as fh:
            fh.write(b"p\xe9ss\n")
        code, said = _decrypt_main(["decrypt", enc, "--passphrase-file", pw])
        assert code == 2 and "is not text" in said, (code, said)
        code, said = _decrypt_main(["decrypt", enc, "-o", os.path.join(tmp, "x.json"),
                                    "--passphrase-file", os.path.join(tmp, "no-such-file")])
        assert code == 2 and "no passphrase" in said, (code, said)
        # an output that can't be written (a folder there, --force): exit 2, and no
        # temporary file of it is left
        out_dir = os.path.join(tmp, "taken")
        os.mkdir(out_dir)
        code, said = _decrypt_main(["decrypt", enc, "-o", out_dir, "--force",
                                    "--passphrase-file", "-"], stdin=PASS + "\n")
        assert code == 2 and out_dir in said, (code, said)
        assert os.path.isdir(out_dir) and not [n for n in os.listdir(tmp)
                                               if n.startswith(".backup.")], os.listdir(tmp)
        # a backup of the same node, later, next to it is named; its folder gone meanwhile:
        # nothing is named (no traceback)
        assert crypto._newer_next_to(os.path.join(tmp, "gone", "x.json.enc"),
                                     crypto.header_of(blob)) is None
    print("backup decrypt: no cryptography, too large, not a backup, the passphrase from "
          "stdin / asked / not given, an output that can't be written (nothing left)  OK")


# ---------------------------------------------------------------------------- the plan helpers
def _info(seq, blocks, size=1000, closed=True, created=None):
    """A segment as reader.segments() gives it: blocks of (first_no, last_no)."""
    bl = [types.SimpleNamespace(first_no=f, last_no=last, nrec=last - f + 1, min_ts=f,
                                max_ts=last) for f, last in blocks]
    header = types.SimpleNamespace(created_ns=created) if created is not None else None
    return types.SimpleNamespace(seq=seq, blocks=bl, size=size, closed=closed, header=header)


def _gap(no, why="damaged", kind="format", records=1):
    attrs = {"why": why, "seq": 3, "error": "bad crc", "kind": kind, "records": records}
    return types.SimpleNamespace(no=no, ts=no, type=R.GAP, sid=0, attrs=attrs)


def _ev(no):
    return types.SimpleNamespace(no=no, ts=no * 10, type=R.FROM_DEVICE, sid=0, attrs={})


class _FakeReader:
    def __init__(self, infos, events):
        self.infos, self.events, self.cursors = infos, events, []

    def segments(self):
        return self.infos

    def iter_events(self, from_ns=None, to_ns=None, cursor=None, **filters):
        self.cursors.append(cursor)
        yield from self.events

    def manifest(self):
        return {"label": "from the manifest"}


def test_plan_helpers():
    assert am.spread("zzzzzz-not-hex") == 0.0 and 0 <= am.spread("ffffff0000000000") < am.SPREAD_S
    empty = _info(1, [], size=500)
    full = _info(2, [(1, 10), (11, 20)], size=2000, created=111)
    # a segment without blocks counts for nothing
    assert am.unsent_bytes([empty, full], 0) == 2000
    assert am.unsent_bytes([empty, full], 10) == 1000
    assert am.newest_no([empty]) == 0 and am.plan([empty], None, False) is None
    assert am.seg_of([full], 99) is None and am.seg_of([full], 5) == [2, 111]
    assert am.at_risk([empty], None, 10_000) is False, "no blocks: nothing at risk"
    assert am.at_risk([full], 0, None) is False, "no limit (a deleted line): not at risk"
    assert am.at_risk([full], 0, 3000) is True
    # a watermark whose segment is gone: the same history when the oldest kept one goes on
    # after it (later number, records after the mark), else another one
    later = _info(5, [(31, 40)], created=555)
    assert am.same_history({"no": 25, "seg": [4, 444]}, [later]) is True
    assert am.same_history({"no": 35, "seg": [4, 444]}, [later]) is False
    assert am.same_history({"no": 25, "seg": [6, 666]}, [later]) is False
    assert am.same_history({"no": 25, "seg": [4, 444]}, [empty]) is False
    # still_damaged: a block that is not there (its segment went) is not passed over
    assert am.still_damaged(_FakeReader([full], []), 77) is False
    print("plan helpers: segments without blocks, a mark whose segment is gone, at risk "
          "without a limit, a block that went is not passed over  OK")


def test_range_damage():
    infos = [_info(1, [(1, 10), (11, 20), (21, 30)])]
    # the reader starts before the block that holds the first record; none holds it: after
    rng = am._Range(_FakeReader(infos, []), 50, 60)
    assert rng._start() == 50
    rng = am._Range(_FakeReader(infos, []), 14, 30)
    assert rng._start() == 10
    # a damaged block wholly before the range is passed; one after its end ends it
    events = [_gap(1, records=10), *(_ev(n) for n in range(11, 21)), _gap(21, records=10)]
    rng = am._Range(_FakeReader(infos, events), 10, 20)
    got = [ev.no for ev in rng.iter_events()]
    assert got == list(range(11, 21)) and rng.damaged is None and not rng.cut, got
    assert rng.count == 10 and (rng.first_ts, rng.last_ts) == (110, 200)
    # a damaged block inside the range: the file ends before it, and says which records
    events = [*(_ev(n) for n in range(11, 15)), _gap(15, records=6), _ev(21)]
    rng = am._Range(_FakeReader(infos, events), 10, 30)
    got = [ev.no for ev in rng.iter_events()]
    assert got == [11, 12, 13, 14] and rng.cut and rng.damaged == (15, 20, "segment 3: bad crc")
    # a segment the limit dropped while it was read: planned again from the same record
    rng = am._Range(_FakeReader(infos, [_ev(11), _gap(12, why="dropped", records=9)]), 10, 30)
    try:
        list(rng.iter_events())
    except am._Replan as e:
        assert e.after == 10
    else:
        raise AssertionError("a dropped segment did not replan")
    # a read that failed (no file descriptor left): never passed over, the file not made
    rng = am._Range(_FakeReader(infos, [_gap(11, kind="io")]), 10, 30)
    try:
        list(rng.iter_events())
    except hx.ExportError as e:
        assert "tried again later" in str(e)
    else:
        raise AssertionError("an io error was passed over")
    # an empty write to the file being made changes nothing
    with tempfile.TemporaryDirectory() as tmp:
        sink = am._Sink(os.path.join(tmp, "f"), False, 100, lambda: None, threading.Event())
        sink.write(b"")
        sink.write(b"abc")
        sink.close()
        assert sink.size == 3 and os.path.getsize(os.path.join(tmp, "f")) == 3
    print("the range of a file: a damaged block before it passed, after it ends it, inside "
          "it cuts the file; a dropped segment replans; an io error is not passed over  OK")


# ---------------------------------------------------------------------------- destination_from
def test_destination_from_types():
    base = {"name": "d", "protocol": "folder", "folder": os.path.abspath("x")}
    for extra, word in (({"host": 5}, "host is text"),
                        ({"enabled": "yes"}, "enabled: use true or false"),
                        ({"port": 1.5}, "The port is a number"),
                        ({"port": True}, "The port is a number"),
                        ({"lines": "some"}, "The lines are all"),
                        ({"lines": [1, 2]}, "The lines are all"),
                        ({"credentials": "pw"}, "The credentials are a JSON object"),
                        ({"credentials": {"token": "x"}}, "Not a credential"),
                        ({"credentials": {"password": 5}}, "password is text")):
        _raises(ConfigError, am.destination_from, {**base, **extra}, word=word)
    d = am.destination_from({**base, "host": None, "port": " 2222 ", "lines": "all"})
    assert (d.host, d.port, d.lines) == ("", 2222, []), d
    d = am.destination_from({**base, "port": "", "lines": None})
    assert (d.port, d.lines) == (0, []), d
    d = am.destination_from({**base, "port": None, "lines": ""})
    assert d.port == 0 and d.lines == []
    print("destination_from: every wrong type said; blank port and lines are the defaults  OK")


# ---------------------------------------------------------------------------- the manager
def config(**more):
    return {"instance_id": "4157000000000005", "admin_ui": {"node_name": "node-e"},
            "mappings": [{"id": MID, "name": "PLC 1", "enabled": False,
                          "serial": {"port": "/dev/ttyS-edge"}, "network": {"port": 47211}},  # fixed port: never started (disabled)
                         {"id": MID2, "name": "PLC 2", "enabled": False,
                          "serial": {"port": "/dev/ttyS-edge2"}, "network": {"port": 47212}}],  # fixed port: never started (disabled)
            **more}


def _traffic(a, key, n, seed=1, size=16):
    line = a.state.history.line(key)
    rng = random.Random(seed)
    sid = line.open_session("raw", "10.0.0.5:5000", "ali", "operator")
    for i in range(n):
        line.to_device(sid, b"cmd%05d " % i + rng.randbytes(size))
        line.from_device(b"rep%05d " % i + rng.randbytes(size))
    line.close_session(sid, "client-closed")
    a.state.history.store(key).flush().result(timeout=60)


def _add(a, **fields):
    data = {"name": "nas", "protocol": "folder", "folder": os.path.join(a.tmp, "archive"),
            "format": "jsonl", "gzip": False, "schedule": "hourly", "lines": [MKEY], **fields}
    return a.loop.run_until_complete(a.state.archive.save_destination(data, user="admin"))


def _files(root):
    return sorted(os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/")
                  for d, _s, ns in os.walk(root) for n in ns)


class _Mem(Destination):
    """A destination in memory: exists / size / put, with failures to order."""

    def __init__(self):
        super().__init__(types.SimpleNamespace(protocol="test", id="00000000000000ee"))
        self.files, self.calls = {}, []
        self.fail_put = None        # an exception put() raises (once per entry)
        self.taken_always = False

    async def connect(self):
        pass

    async def size(self, path):
        return len(self.files[path]) if path in self.files else None

    async def exists(self, path):
        return self.taken_always or path in self.files

    async def put(self, src, path):
        self.calls.append(("put", path))
        if self.fail_put:
            raise self.fail_put.pop(0)
        self.files[path] = src if isinstance(src, bytes) else open(src, "rb").read()


def test_changes_refused():
    with App(config()) as a:
        arch = a.state.archive
        loop = a.loop
        dest = _add(a)
        for coro, exc in ((arch.save_destination({"name": "x"}, "00000000000000ff"), KeyError),
                          (arch.delete_destination("00000000000000ff"), KeyError),
                          (arch.pin_host_key("00000000000000ff", "ssh-ed25519 AAAA"), KeyError),
                          (arch.acknowledge_missed("00000000000000ff"), KeyError)):
            try:
                loop.run_until_complete(coro)
            except exc:
                pass
            else:
                raise AssertionError(f"{coro} did not raise {exc.__name__}")
        # at most ARCHIVE_DESTINATIONS_MAX destinations
        for i in range(cfgmod.ARCHIVE_DESTINATIONS_MAX - 1):
            _add(a, name=f"d{i}", folder=os.path.join(a.tmp, f"d{i}"))
        try:
            _add(a, name="one too many", folder=os.path.join(a.tmp, "many"))
        except ConfigError as e:
            assert str(cfgmod.ARCHIVE_DESTINATIONS_MAX) in str(e), e
        else:
            raise AssertionError("more destinations than the maximum")
        assert len(a.state.config.history.archive.destinations) == cfgmod.ARCHIVE_DESTINATIONS_MAX
        # a folder whose check against the allowed folders fails (it can't be resolved): it
        # is refused, never let through
        real = cfgmod.archive_folder_inside

        def broken(*_a, **_k):
            raise OSError("permission denied")

        a.state.config.history.archive.allowed_folders = [a.tmp]
        cfgmod.archive_folder_inside = broken
        try:
            loop.run_until_complete(arch.save_destination(
                {"folder": os.path.join(a.tmp, "elsewhere")}, dest.id))
        except ConfigError as e:
            assert "elsewhere" in str(e) or "allowed" in str(e) or a.tmp in str(e), e
        else:
            raise AssertionError("a folder whose check failed was let through")
        finally:
            cfgmod.archive_folder_inside = real
            a.state.config.history.archive.allowed_folders = None
        assert arch.destination(dest.id).folder == os.path.join(a.tmp, "archive")
        # the backup passphrase without cryptography: refused, said what installs it
        real_missing = crypto.missing
        crypto.missing = lambda: types.SimpleNamespace(hint="pip install cryptography")
        try:
            loop.run_until_complete(arch.set_passphrase("a long enough passphrase"))
        except ConfigError as e:
            assert "pip install cryptography" in str(e), e
        else:
            raise AssertionError("a passphrase without cryptography")
        finally:
            crypto.missing = real_missing
        assert not a.state.config.history.archive.backup_secret
        # a destination switched off is "off" in its status
        loop.run_until_complete(arch.save_destination({"enabled": False}, dest.id))
        assert arch.status(dest.id)["state"] == "off"
    print("changes refused: unknown destinations, one too many, a folder whose check "
          "failed, a passphrase without cryptography; a destination off says so  OK")


def test_state_files_damaged():
    with App(config()) as a:
        arch = a.state.archive
        os.makedirs(arch.folder, exist_ok=True)
        # archive.json that is no JSON: said, every destination from the oldest record
        with open(arch.path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        with open(arch.missed_path, "w", encoding="utf-8") as fh:
            fh.write("[also not")
        os.makedirs(arch.tmp, exist_ok=True)
        for n in ("up.half1", "up.half2"):
            with open(os.path.join(arch.tmp, n), "wb") as fh:
                fh.write(b"x" * 10)
        arch._load()
        assert arch._marks == {} and arch._status == {}
        said = "\n".join(a.lines)
        assert "archive.json can't be read" in said and "starts again from the oldest" in said
        assert "archive-missed.json can't be read" in said
        assert os.listdir(arch.tmp) == [], "what a stop left half made is removed"
        # entries that are no entries are passed over; the good ones kept
        with open(arch.path, "w", encoding="utf-8") as fh:
            json.dump({"destinations": {"00000000000000a1": {"status": {
                "failures": 0, "line_errors": {MKEY: {"failures": 0, "error": "x"},
                                               MKEY2: "not an entry",
                                               "m-a00000000003": {"failures": 2,
                                                                  "error": "refused"}}}}}},
                      fh)
        with open(arch.missed_path, "w", encoding="utf-8") as fh:
            json.dump({"destinations": {"00000000000000a1": "not an entry",
                                        "00000000000000a2": {"missed": "many"},
                                        "00000000000000a3": {"missed": 5, "upto": [1, 2]},
                                        "00000000000000a4": {"missed": 4, "acknowledged": 9,
                                                             "upto": {MKEY: 40},
                                                             "seen": {MKEY: 37}}}}, fh)
        arch._status = {}
        arch._load()
        errors = arch._status["00000000000000a1"]["line_errors"]
        assert set(errors) == {"m-a00000000003"} and errors["m-a00000000003"]["failures"] == 2
        assert "00000000000000a2" not in arch._status and "00000000000000a3" not in arch._status
        st = arch._status["00000000000000a4"]
        assert (st["missed"], st["missed_acknowledged"]) == (4, 4), "acknowledged at most all"
        assert arch._missed_upto[("00000000000000a4", MKEY)] == 40
        assert arch._dropped_seen[("00000000000000a4", MKEY)] == 37
        # archive.json can't be written (a folder in its place): logged, nothing half
        # written left next to it
        os.remove(arch.path)
        os.mkdir(arch.path)
        try:
            a.loop.run_until_complete(arch._save())
        finally:
            os.rmdir(arch.path)
        assert f"{arch.path} can't be written" in "\n".join(a.lines)
        assert not [n for n in os.listdir(arch.folder) if n.startswith(".archive.")], \
            os.listdir(arch.folder)
        a.loop.run_until_complete(arch.close())
    print("archive.json / archive-missed.json: damaged ones said and started afresh, entries "
          "that are none passed over, an unwritable one logged with nothing left  OK")


def test_watcher_decisions():
    real_space = storage.space
    with App(config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        arch = a.state.archive
        loop = a.loop
        try:
            _traffic(a, MKEY, 20)
            dest = _add(a, schedule="segment", lines=[])
            # a destination deleted meanwhile: its due time goes; one busy is passed by
            due = {"00000000000000ff": 1.0}
            arch._workers[dest.id] = loop.create_future()
            loop.run_until_complete(arch._check(due, True))
            assert "00000000000000ff" not in due and dest.id not in due, due
            arch._workers.pop(dest.id).cancel()
            # "segment": a round when a line's newest segment number moves
            arch._seen_seq[(dest.id, MKEY)] = -1
            ran = []

            async def fake_run(dest_id, reasons):
                ran.append(reasons)
                arch._workers.pop(dest_id, None)

            arch._run = fake_run
            loop.run_until_complete(arch._check(due, False))
            loop.run_until_complete(asyncio.sleep(0))
            assert ran and "segment" in ran[-1], ran
            # config.json changed and the destination receives the backups: "backup"
            if need("cryptography", what="encrypted configuration backups"):
                real_n = crypto.LOG2_N
                crypto.LOG2_N = 10
                try:
                    loop.run_until_complete(arch.set_passphrase("a long enough passphrase"))
                finally:
                    crypto.LOG2_N = real_n
                loop.run_until_complete(arch.save_destination({"backups": True}, dest.id))
                ran.clear()
                loop.run_until_complete(arch._check(due, False))
                loop.run_until_complete(asyncio.sleep(0))
                assert ran and "backup" in ran[-1], ran
                assert loop.run_until_complete(arch._backup_changed(dest.id)) is True
                (arch._marks.setdefault(dest.id, {}))["backup"] = {
                    "digest": arch._config_digest()}
                assert loop.run_until_complete(arch._backup_changed(dest.id)) is False
            # a line whose history can't be read: measured as empty, the others go on
            real_look = arch._look

            def look(key):
                if key == MKEY2:
                    raise OSError("no file descriptor left")
                return real_look(key)

            _traffic(a, MKEY2, 5)
            arch._look = look
            real_folders = a.state.history._folders
            a.state.history._folders = lambda: (_ for _ in ()).throw(OSError("gone"))
            try:
                got = arch._measure([arch.destination(dest.id)])[dest.id]
            finally:
                del arch._look
                a.state.history._folders = real_folders
            assert got[MKEY2]["unsent"] == 0 and got[MKEY2]["last_seq"] == 0, got[MKEY2]
            assert got[MKEY]["unsent"] > 0
            # the disk's size unknown: not low, the margin the default, no room known
            storage.space = lambda _p: None
            assert arch._disk_low() is False and arch.margin() == am.SPACE_MARGIN
            assert arch._room(dest.id) is None
        finally:
            storage.space = real_space
            loop.run_until_complete(arch.close())
            loop.run_until_complete(a.state.history.close())
    print("watcher: a deleted destination's due time dropped, a busy one passed, a segment "
          "closing / config.json changing start a round, a line that can't be read  OK")


def test_watcher_survives():
    with App(config()) as a:
        arch = a.state.archive
        calls = []

        async def failing(due, first):
            calls.append(first)
            if len(calls) == 1:
                raise RuntimeError("boom in the check")

        arch._check = failing
        a.loop.run_until_complete(arch.start())

        async def wait():
            arch.wake()
            deadline = time.monotonic() + 20
            while len(calls) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
                arch.wake()   # (also right before the close below: it ends all the same)

        a.loop.run_until_complete(wait())
        assert len(calls) >= 2 and calls[0] is True, calls
        assert any("the check failed: RuntimeError('boom in the check')" in x for x in a.lines)
        a.loop.run_until_complete(arch.close())
    print("watcher: a check that raises is logged, the next one runs  OK")


def test_close_right_after_a_wake():
    """close() ends when the watcher was woken a moment before (a segment closed, Upload
    now): on Python 3.10 / 3.11 asyncio.wait_for lost the cancellation then (gh-86296) and
    close() waited for the watcher for good."""
    for turns in (0, 1, 2, 3):   # (loop turns between the wake and the close)
        with App(config()) as a:
            arch = a.state.archive
            a.loop.run_until_complete(arch.start())

            async def woken_then_closed():
                await asyncio.sleep(0.05)   # (the watcher waits for its wake event)
                arch.wake()
                for _ in range(turns):
                    await asyncio.sleep(0)
                closing = asyncio.ensure_future(arch.close())
                done, _ = await asyncio.wait({closing}, timeout=10)
                if not done:   # (so the test ends: cancelled once more, it does)
                    for t in asyncio.all_tasks():
                        if t.get_name() == "history-archive":
                            t.cancel()
                    await asyncio.wait({closing}, timeout=10)
                return bool(done)

            assert a.loop.run_until_complete(woken_then_closed()), \
                f"close() {turns} loop turn(s) after a wake did not end"
            assert arch._task is None and not arch.started
    print("close() right after a wake of the watcher ends (no cancellation lost)  OK")


def _asyncwait_cases() -> None:
    from ser2netweb import asyncwait

    async def cases():
        assert await asyncwait.wait_for(asyncio.sleep(0, "done"), 1) == "done"
        try:
            await asyncwait.wait_for(_raise_it(KeyError("k")), 1)
        except KeyError as e:
            assert e.args == ("k",)
        else:
            raise AssertionError("its exception is raised")
        started = asyncio.Event()
        ended = []

        async def slow():
            started.set()
            try:
                await asyncio.sleep(30)
            finally:
                ended.append(1)

        t0 = time.monotonic()
        try:
            await asyncwait.wait_for(slow(), 0.05)
        except asyncio.TimeoutError:
            pass
        else:
            raise AssertionError("no timeout")
        assert ended == [1] and time.monotonic() - t0 < 5, ended   # (cancelled, its end awaited)
        assert await asyncwait.wait_for(asyncio.sleep(0.01, "late"), None) == "late"
        # a cancellation of the caller cancels what it waits for, and is raised
        ended.clear()
        caller = asyncio.ensure_future(asyncwait.wait_for(slow(), 30))
        await asyncio.sleep(0.02)
        caller.cancel()
        await asyncio.wait({caller}, timeout=5)
        assert caller.cancelled() and ended == [1], (caller, ended)
        # the loop of a watcher woken just before it is cancelled: it ends, whatever the
        # loop turns between the two
        for turns in range(4):
            wake = asyncio.Event()
            rounds = []

            async def watcher():
                while True:
                    try:
                        await asyncwait.wait_for(wake.wait(), 30)
                    except asyncio.TimeoutError:
                        pass
                    wake.clear()
                    rounds.append(1)

            task = asyncio.ensure_future(watcher())
            await asyncio.sleep(0.02)
            wake.set()
            for _ in range(turns):
                await asyncio.sleep(0)
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=5)
            assert done and task.cancelled(), f"{turns} turn(s): the watcher went on"

    asyncio.run(cases())


async def _raise_it(e: BaseException):
    raise e


def test_asyncwait():
    from ser2netweb import asyncwait

    _asyncwait_cases()   # (this Python's: asyncio.wait_for itself on 3.12+)
    fixed = asyncwait._FIXED
    asyncwait._FIXED = False   # (the one of Python 3.10 / 3.11, here too)
    try:
        _asyncwait_cases()
    finally:
        asyncwait._FIXED = fixed
    print("asyncwait.wait_for: result, exception, timeout (cancelled, its end awaited), no "
          "timeout, a cancellation passed on - never lost after a wake (both ways)  OK")


def test_round_failures():
    with App(config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        arch = a.state.archive
        loop = a.loop
        try:
            assert loop.run_until_complete(arch.round("00000000000000ff")) is False
            _traffic(a, MKEY, 10)
            dest = _add(a)
            st = arch._st(dest.id)
            # a line taken off (its error goes); every line in its own back-off: nothing to
            # do, the destination's next try is the line's
            st["line_errors"] = {"m-a000000000ff": {"failures": 1, "error": "x"},
                                 MKEY: {"failures": 1, "error": "refused",
                                        "retry_at": am._mono() + 100}}
            st["retry"] = True
            assert loop.run_until_complete(arch.round(dest.id)) is False
            assert set(st["line_errors"]) == {MKEY} and st["retry_at"] == \
                st["line_errors"][MKEY]["retry_at"], st
            st["line_errors"] = {}
            st["retry"] = False
            # an error of no known kind in the round: the destination fails with its name
            real_pending = arch._pending

            async def strange(dest_, conn, waiting=()):
                raise KeyError("strange")

            arch._pending = strange
            assert loop.run_until_complete(arch.round(dest.id)) is False
            assert arch.status(dest.id)["state"] == "failing" and \
                arch.status(dest.id)["error"] == "KeyError", arch.status(dest.id)
            assert any("KeyError('strange')" in x for x in a.lines)
            # an SFTP host key to confirm met while a line is sent: the round stops there
            arch._pending = real_pending
            real_send = arch._send_line

            async def host_key(dest_, conn, key):
                raise HostKeyUnknown("ssh-ed25519 AAAA", "SHA256:abc")

            arch._send_line = host_key
            assert loop.run_until_complete(arch.round(dest.id, ["asked"])) is False
            assert arch.status(dest.id)["state"] == "host-key"
            # cancelled half way: idle again, the cancel goes on
            started = asyncio.Event()

            async def slow(dest_, conn, key):
                started.set()
                await asyncio.sleep(60)

            arch._send_line = slow

            async def cancel_it():
                t = asyncio.ensure_future(arch.round(dest.id, ["asked"]))
                await started.wait()
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    return True
                return False

            assert loop.run_until_complete(cancel_it()) is True
            assert arch._st(dest.id)["state"] == "idle" and not arch._st(dest.id)["uploading"]
            arch._send_line = real_send
            # cancelled while its file is made: the build is told to stop
            told = threading.Event()
            in_make = threading.Event()

            def make(reader, key, label, fmt, gz, p, head, dest_, stop):
                in_make.set()
                if stop.wait(20):   # (until the round says stop)
                    told.set()
                raise am.NotMade("stopped")

            arch._make = make

            async def cancel_make():
                t = asyncio.ensure_future(arch.round(dest.id, ["asked"]))
                while not in_make.is_set():
                    await asyncio.sleep(0.005)
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
                for _ in range(2000):   # (the make thread notices it)
                    if told.is_set():
                        break
                    await asyncio.sleep(0.01)

            _traffic(a, MKEY, 5, seed=2)
            loop.run_until_complete(cancel_make())
            assert told.is_set(), "the build was not told to stop"
            # a file of nothing an export shows (made empty): the watermark moves, nothing
            # is sent (and its file, gone already, is not missed)
            del arch._make
            before = dict(arch._marks.get(dest.id, {}).get("lines", {}).get(MKEY) or {})
            gone = os.path.join(a.tmp, "made-and-gone")

            def empty(reader, key, label, fmt, gz, p, head, dest_, stop):
                return am.Made(gone, "0" * 64, 0, None, None, 0)

            arch._make = empty
            assert loop.run_until_complete(arch.round(dest.id, ["asked"])) is True
            after = arch._marks[dest.id]["lines"][MKEY]
            newest = am.newest_no(a.state.history.reader(MKEY).segments())
            assert after["no"] == newest and after.get("no") != before.get("no"), (before, after)
            assert arch.status(dest.id)["files"] == 0
            del arch._make
        finally:
            loop.run_until_complete(arch.close())
            loop.run_until_complete(a.state.history.close())
    print("round: unknown destination, every line in its back-off, an error of no known kind, "
          "a host key met by a line, cancelled half way (and while its file is made); a "
          "file of nothing moves the watermark  OK")


def test_backup_fails_with_lines():
    if not need("cryptography", what="encrypted configuration backups"):
        return
    with App(config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        arch = a.state.archive
        loop = a.loop
        real_n = crypto.LOG2_N
        crypto.LOG2_N = 10
        try:
            loop.run_until_complete(arch.set_passphrase("a long enough passphrase"))
            _traffic(a, MKEY, 10)
            dest = _add(a, backups=True)
            real_send, real_backup = arch._send_line, arch._send_backup

            async def line_fails(dest_, conn, key):
                raise am.NotMade("the data disk is full")

            async def backup_fails(dest_, conn):
                raise UploadError("the share is read-only")

            arch._send_line, arch._send_backup = line_fails, backup_fails
            assert loop.run_until_complete(arch.round(dest.id, ["asked"])) is False
            said = "\n".join(a.lines)
            assert "the configuration backup: the share is read-only" in said, said[-800:]
            assert arch.status(dest.id)["error"] == "the data disk is full"
            # the lines go, the backup fails: the round fails with the backup's error
            arch._send_line = real_send
            assert loop.run_until_complete(arch.round(dest.id, ["asked"])) is False
            assert arch.status(dest.id)["error"] == "the share is read-only", arch.status(dest.id)
            assert [f for f in _files(os.path.join(a.tmp, "archive")) if f.endswith(".jsonl")]
            # no config.json to back up: nothing sent, no failure
            arch._send_backup = real_backup
            real_bytes = arch._config_bytes
            arch._config_bytes = lambda: None
            conn = _Mem()
            loop.run_until_complete(arch._send_backup(arch.destination(dest.id), conn))
            assert conn.calls == []
            arch._config_bytes = real_bytes
            # no cryptography: the backup can't be made, said as such
            real_missing = crypto.missing
            crypto.missing = lambda: "cryptography is not installed"
            try:
                loop.run_until_complete(arch._send_backup(arch.destination(dest.id), conn))
            except UploadError as e:
                assert "can't be encrypted" in str(e), e
            else:
                raise AssertionError("a backup without cryptography")
            finally:
                crypto.missing = real_missing
            # config.json gone: no bytes (not a crash)
            real_path = a.state.store.path
            a.state.store.path = os.path.join(a.tmp, "no-such", "config.json")
            try:
                assert arch._config_bytes() is None and arch._config_digest() is None
            finally:
                a.state.store.path = real_path
        finally:
            crypto.LOG2_N = real_n
            loop.run_until_complete(arch.close())
            loop.run_until_complete(a.state.history.close())
    print("backup: fails with the lines (logged), fails alone (the round's error), no "
          "config.json, no cryptography  OK")


def test_names_and_sidecars():
    with App(config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        arch = a.state.archive
        loop = a.loop
        try:
            _traffic(a, MKEY, 10)
            dest = _add(a)
            d = arch.destination(dest.id)
            # every name taken up to SUFFIX_MAX: said, with what to add to the template
            conn = _Mem()
            conn.taken_always = True
            try:
                loop.run_until_complete(arch._free(conn, "a/b.log", "log"))
            except UploadError as e:
                assert "files of that name are there already" in str(e), e
            else:
                raise AssertionError("a name after SUFFIX_MAX")
            # put() always says the name is taken: no free name
            conn = _Mem()
            conn.fail_put = [NameTaken("x") for _ in range(template.SUFFIX_MAX + 1)]
            try:
                loop.run_until_complete(arch._put_new(conn, b"data", "a/b.log", "log"))
            except UploadError as e:
                assert "no free name" in str(e), e
            else:
                raise AssertionError("put after SUFFIX_MAX")
            assert len(conn.calls) == template.SUFFIX_MAX
            # a .sha256 that can't go up: kept, sent at the next round's start (one there
            # already counts as sent)
            conn = _Mem()
            loop.run_until_complete(arch._put_sidecar(d, conn, "x/a.jsonl.sha256", ""))
            assert conn.calls == [], "no text: nothing sent"
            conn.fail_put = [NameTaken("there")]
            loop.run_until_complete(arch._put_sidecar(d, conn, "x/a.jsonl.sha256", "abc\n"))
            conn.fail_put = [UploadError("connection lost")]
            try:
                loop.run_until_complete(arch._put_sidecar(d, conn, "x/b.jsonl.sha256", "def\n"))
            except UploadError:
                pass
            else:
                raise AssertionError("a sidecar that failed did not raise")
            conn.fail_put = [UploadError("connection lost again")]
            try:
                loop.run_until_complete(arch._put_sidecar(d, conn, "x/c.jsonl.sha256", "ghi\n"))
            except UploadError:
                pass
            pending = arch._marks[dest.id]["pending"]
            assert [p["path"] for p in pending] == ["x/b.jsonl.sha256", "x/c.jsonl.sha256"]
            with open(arch.path, encoding="utf-8") as fh:
                assert json.load(fh)["destinations"][dest.id]["pending"] == pending, \
                    "kept over a restart"
            conn = _Mem()
            conn.fail_put = [NameTaken("went up after all")]
            loop.run_until_complete(arch._pending(d, conn))
            assert "pending" not in arch._marks[dest.id]
            assert conn.files == {"x/c.jsonl.sha256": b"ghi\n"}, conn.files
            # a template whose name is too long once filled in: the line fails, said
            long = "/".join(["{line}" + "中" * 79] * 4)
            loop.run_until_complete(arch.save_destination({"template": long}, dest.id))
            assert loop.run_until_complete(arch.round(dest.id)) is False
            st = arch.status(dest.id)
            assert "longer than" in st["error"], st
            # a deleted line's name comes from its manifest, or is its key
            assert arch._label("m-a000000000aa") == "m-a000000000aa"
            folder = os.path.join(arch.folder, "m-a000000000aa")
            os.mkdir(folder)
            with open(os.path.join(folder, "manifest.json"), "w", encoding="utf-8") as fh:
                json.dump({"anchor": "00" * 32, "anchor_seq": 1, "label": "Old PLC"}, fh)
            assert arch._label("m-a000000000aa") == "Old PLC"
        finally:
            loop.run_until_complete(arch.close())
            loop.run_until_complete(a.state.history.close())
    print("names: none free after SUFFIX_MAX, put always taken; .sha256 that failed sent at "
          "the next round; a name too long fails the line; a deleted line's name  OK")


def test_build_edges():
    with App(config(history={"default_mb": 100, "lines": {MKEY: {"mb": 1}}})) as a:
        a.loop.run_until_complete(a.state.history.start())
        arch = a.state.archive
        loop = a.loop
        try:
            _traffic(a, MKEY, 1500, size=60)   # (several segments of 128 KB)
            dest = arch.destination(_add(a, format="text").id)
            reader = a.state.history.reader(MKEY)
            infos = reader.segments()
            p = am.plan(infos, None, False)
            p.upto = p.after + 50
            # a console encoding that is none: the file is made in UTF-8
            a.state.config.get_mapping(MID).options.console_encoding = "no-such-codec"
            made = arch._make(reader, MKEY, "PLC 1", "text", False, p, None, dest)
            with open(made.path, "rb") as fh:
                assert b"rep00000" in fh.read() or made.count
            os.remove(made.path)
            assert 0 < made.count <= 50, made   # (a snapshot is no event of a file)
            # stopped while made (the round ended): "stopped", nothing left in .archive-tmp
            stop = threading.Event()
            stop.set()
            p = am.plan(infos, None, False)
            try:
                arch._make(reader, MKEY, "PLC 1", "text", False, p, None, dest, stop)
            except UploadError as e:
                assert "stopped" in str(e), e
            else:
                raise AssertionError("a stopped build made a file")
            assert os.listdir(arch.tmp) == [], os.listdir(arch.tmp)
            # the raw archive: cancelled while it is made, or while its digest is taken
            closed = [i for i in reader.segments() if i.closed and i.blocks]
            assert closed, "closed segments"
            p = am.plan(reader.segments(), None, True)
            try:
                arch._make(reader, MKEY, "PLC 1", "raw", False, p, None, dest, stop)
            except am.NotMade as e:
                assert "cancelled" in str(e), e
            else:
                raise AssertionError("a cancelled raw build made a file")
            assert os.listdir(arch.tmp) == []
            late = threading.Event()
            real_write = am.write_archive

            def then_stop(*args, **kw):
                out = real_write(*args, **kw)
                late.set()   # (the round ends once the archive is written)
                return out

            am.write_archive = then_stop
            try:
                p = am.plan(reader.segments(), None, True)
                arch._make(reader, MKEY, "PLC 1", "raw", False, p, None, dest, late)
            except am.NotMade as e:
                assert "cancelled" in str(e), e
            else:
                raise AssertionError("a raw build cancelled at its digest made a file")
            finally:
                am.write_archive = real_write
            assert os.listdir(arch.tmp) == []
            # a raw archive that could not be made whole (the disk filled, its file gone):
            # not made, said, nothing left
            import errno

            def no_room(folder, path, **kw):
                os.remove(path)
                raise OSError(errno.ENOSPC, "No space left on device")

            am.write_archive = no_room
            try:
                p = am.plan(reader.segments(), None, True)
                arch._make(reader, MKEY, "PLC 1", "raw", False, p, None, dest)
            except am.NotMade as e:
                assert "could not be made whole (No space left on device)" in str(e), e
            else:
                raise AssertionError("a raw archive that failed was made")
            finally:
                am.write_archive = real_write
            assert os.listdir(arch.tmp) == []
            # an export that raises an UploadError of its own: passed on as it is
            real_iter = hx.iter_export

            def refused(*_a, **_k):
                raise am.NotMade("the data disk is almost full")
                yield b""

            hx.iter_export = refused
            try:
                p = am.plan(reader.segments(), None, False)
                arch._make(reader, MKEY, "PLC 1", "text", False, p, None, dest)
            except am.NotMade as e:
                assert "almost full" in str(e), e
            else:
                raise AssertionError("the export's error went unsaid")
            finally:
                hx.iter_export = real_iter
            assert os.listdir(arch.tmp) == []
        finally:
            loop.run_until_complete(arch.close())
            loop.run_until_complete(a.state.history.close())
    print("the file being made: a console encoding that is none (UTF-8), stopped (nothing "
          "left), a raw archive cancelled while made and at its digest, an export's own "
          "upload error  OK")


def test_admin_calls():
    with App(config()) as a:
        arch = a.state.archive
        loop = a.loop
        dest = _add(a)
        # Test connection on an error of no known kind: failed, the error's kind said
        real = FolderDestination.check

        async def odd(self):
            raise RuntimeError("odd")

        FolderDestination.check = odd
        try:
            got = loop.run_until_complete(arch.test(arch.destination(dest.id)))
        finally:
            FolderDestination.check = real
        assert got == {"ok": False, "detail": "RuntimeError"}, got
        # the preview of a configuration backup's name, and of a line's with no line yet
        got = arch.preview("", backup=True)
        assert got["error"] == "" and got["path"].startswith("node-e/config/node-e_config_") \
            and got["path"].endswith("." + crypto.EXTENSION), got
        got = arch.preview("{line}/{port}_{tcp}.{ext}", fmt="nope", gz=False)
        assert got["line"] == MKEY and got["path"] == "PLC_1/ttyS-edge_47211.log", got
        got = arch.preview("{line}.{ext}", fmt="raw", gz=True)
        assert got["path"] == "PLC_1.zip", got
        # acknowledging the records dropped: the announce markers of that destination go
        arch._st(dest.id)["missed"] = 7
        arch._dropped_said[(dest.id, MKEY)] = {"notified_at": 1.0}
        arch._dropped_said[("00000000000000ab", MKEY)] = {"notified_at": 1.0}
        n = loop.run_until_complete(arch.acknowledge_missed(dest.id, 5, user="admin"))
        assert n == 5 and (dest.id, MKEY) not in arch._dropped_said and \
            ("00000000000000ab", MKEY) in arch._dropped_said
        # wake(): the watcher's event set once it runs
        arch._wake = asyncio.Event()
        arch.changed(dest.id)
        assert arch._wake.is_set()
    with App(config(mappings=[])) as a:   # (no line yet: an example's name)
        got = a.state.archive.preview("{line}/{port}_{tcp}.{ext}", gz=False)
        assert got["line"] == "" and got["path"] == "line/ttyUSB0_4001.log", got
    print("admin calls: Test connection on an odd error, previews of a backup and with no "
          "line, acknowledge drops the markers, wake  OK")


def main():
    test_template_refusals()
    test_crypto_refusals()
    test_decrypt_command_edges()
    test_plan_helpers()
    test_range_damage()
    test_destination_from_types()
    test_changes_refused()
    test_state_files_damaged()
    test_watcher_decisions()
    test_watcher_survives()
    test_close_right_after_a_wake()
    test_asyncwait()
    test_round_failures()
    test_backup_fails_with_lines()
    test_names_and_sidecars()
    test_build_edges()
    test_admin_calls()
    print("\nPASS: the archive's edges (template, crypto, manager)")


if __name__ == "__main__":
    main()
