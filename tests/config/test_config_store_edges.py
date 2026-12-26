"""config.json's store where files are not what it expects, and small readers of
config.py whose odd inputs only a hand-edited file or a model built in code gives.

Checked here (in-process, files in a temporary data directory):
  * changed_on_disk(): a config.json that is no UTF-8 any more counts as changed (its
    mtime), one that can't be reached (a folder without access, POSIX) as unknown (None);
  * backups/: a "backup" that is a folder, a backup whose name is no real time, one that is
    no JSON, a link to nothing (POSIX): listed, pruned, searched for an account and saved
    next to without an exception, each with what can be told of it;
  * who wrote the backups (authors.json): a file that holds no object, one that is a folder
    (each save and deleting every backup log a WARNING and go on), the last note taken out;
  * save(backup=False) over a config.json that is no JSON keeps it in backups/;
  * an edit made outside ser2netweb in another encoding is kept byte for byte, one with a
    byte order mark is read, one this account can't read is moved into backups/;
  * an authors.json that can't be read now is left as it is; no temporary copy stays;
  * a config.json that is no object ([], null, 0, false, a list of pairs) is refused by a
    start and an account command, never read as an empty configuration and saved;
  * remove_when_free() tries a refused removal again for REPLACE_WAIT_S, then raises;
  * small readers: a big int for a float setting, values JSON can't write in messages, a
    fleet / archive address with a port that is none, proxies in other digits, a valid
    backup key, content rules, unit maps, TLS file messages, LDAP / OIDC names, the ports
    of pools, CAN services and cluster discovery next to odd bind IPs.

Run: python3 tests/config/test_config_store_edges.py
"""
import errno
import json
import os
import shutil
import sys
import tempfile
import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import config as C
from ser2netweb.config import AppConfig, ConfigStore, MappingConfig

POSIX = os.name == "posix"
ROOT = POSIX and os.geteuid() == 0  # (root reads and writes past the permissions)


class Store:
    """A ConfigStore in a fresh data directory, with what it logs."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="s2n_store_")
        self.store = ConfigStore(os.path.join(self.dir, "config.json"))
        self.logged: list[str] = []
        self.store.log = self.logged.append

    def write(self, name: str, data) -> str:
        path = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        return path

    def close(self):
        for root, dirs, _files in os.walk(self.dir):
            for d in dirs:  # (a test may have taken the permissions away)
                try:
                    os.chmod(os.path.join(root, d), 0o700)
                except OSError:
                    pass
        shutil.rmtree(self.dir, ignore_errors=True)
        C.set_data_dir(None)


def config_with(name="m", port=4001) -> AppConfig:
    return AppConfig.from_dict({"mappings": [{"name": name, "serial": {"port": "/dev/ttyS1"},
                                              "network": {"bind_ip": "127.0.0.1",
                                                          "port": port}}]})


def test_changed_on_disk_edges():
    s = Store()
    try:
        s.store.save(config_with())
        assert s.store.changed_on_disk() is None
        time.sleep(0.01)
        s.write("config.json", b"\xff\xfe not UTF-8 \x80")  # (a stat that differs)
        st = os.stat(s.store.path)
        os.utime(s.store.path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        changed = s.store.changed_on_disk()
        assert changed == os.stat(s.store.path).st_mtime, changed
        if POSIX and not ROOT:
            os.chmod(s.dir, 0)
            try:
                assert s.store.changed_on_disk() is None, "an unreachable file was 'changed'"
            finally:
                os.chmod(s.dir, 0o700)
        else:
            print("SKIP: an unreachable config.json (POSIX, not as root)")
    finally:
        s.close()
    print("changed_on_disk: no UTF-8 -> its mtime; an unreachable folder -> unknown  OK")


def test_odd_entries_in_backups():
    s = Store()
    try:
        st = s.store
        st.save(config_with(port=4001))
        st.save(config_with(port=4002))
        assert len(st.backup_names()) == 2
        bdir = st.backup_dir
        # a name that matches the backups' but is no time, a file that is no JSON, a folder
        os.makedirs(os.path.join(bdir, "config-29991231T235959Z.json"))
        s.write("backups/config-20261399T999999Z.json", "{not json")
        s.write("backups/config-19991399T000000Z.json", "{}")  # (old, past the newest kept)
        s.write("backups/config-19990101T000000Z-3.json", json.dumps(
            {"users": [{"username": "gone", "role": "admin"}], "mappings": []}))
        if POSIX:
            os.symlink(os.path.join(bdir, "nowhere"),
                       os.path.join(bdir, "config-20000101T000000Z.json"))
        listed = {b["name"]: b for b in st.backups()}
        folder = listed["config-29991231T235959Z.json"]
        assert folder["mappings"] is None and folder["accounts"] == [], folder
        bad_time = listed["config-20261399T999999Z.json"]
        assert bad_time["mappings"] is None and bad_time["file_time"] == "", bad_time
        assert bad_time["size"] == len("{not json")
        if POSIX:
            dangling = listed["config-20000101T000000Z.json"]
            assert dangling["size"] == 0 and dangling["mappings"] is None, dangling
        else:
            print("SKIP: a backup that links to nothing (symbolic links: POSIX)")
        # removing an account: the unreadable ones are left as they are, the others searched
        assert st.remove_account("gone") == 1
        with open(os.path.join(bdir, "config-19990101T000000Z-3.json"), encoding="utf-8") as fh:
            assert json.load(fh)["users"] == []
        # the newest "backup" is a folder: a save still writes config.json and keeps a backup
        kept = st.save(config_with(port=4003))
        assert kept is True and st.load().mappings[0].network.port == 4003
        # pruning by age: a name that is no time is never pruned (nor counted as old)
        gone = st.prune_backups(3600, time.time())
        assert "config-20261399T999999Z.json" not in gone
        assert "config-19991399T000000Z.json" not in gone
        assert "config-19991399T000000Z.json" in st.backup_names()
        assert "config-19990101T000000Z-3.json" in gone, gone
        assert not any("WARNING" in line for line in s.logged), s.logged
    finally:
        s.close()
    print("backups/: a folder, a name that is no time, no JSON, a link to nothing — listed, "
          "searched, pruned, saved next to  OK")


def test_authors_file_edges():
    s = Store()
    try:
        st = s.store
        st.save(config_with(port=4001), author={"user": "ann", "via": "web"})
        first = st.backup_names()[0]
        assert st.authors()[first]["user"] == "ann"
        authors = os.path.join(st.backup_dir, C.AUTHORS_FILE)
        # a file that holds no object: no author is known, and the next note replaces it
        with open(authors, "w", encoding="utf-8") as fh:
            fh.write("[1, 2]")
        assert st.authors() == {}
        st.save(config_with(port=4002), author={"user": "bob", "via": "api"})
        assert [a["user"] for a in st.authors().values()] == ["bob"], st.authors()
        # taking out the last note removes the file
        assert st.remove_author("bob") == 1
        assert not os.path.exists(authors)
        # authors.json is a folder: saves still work, each logs that the note was not kept
        os.makedirs(authors)
        st.save(config_with(port=4003), author={"user": "cy", "via": "web"})
        assert st.load().mappings[0].network.port == 4003
        warned = [line for line in s.logged if "could not update who wrote" in line]
        assert warned and C.AUTHORS_FILE in warned[0], s.logged
        assert not [n for n in os.listdir(st.backup_dir) if n.endswith(".tmp")], \
            "a temporary file was left behind"
        # deleting every backup: the backups go, the folder in the way is said
        n = len(st.backup_names())
        assert st.delete_backups() == n and st.backup_names() == []
        assert any("could not delete" in line and C.AUTHORS_FILE in line for line in s.logged), \
            s.logged
    finally:
        s.close()
    print("authors.json: no object, the last note out, a folder in its place (saves and "
          "deleting backups go on, logged)  OK")


def test_authors_that_cannot_be_read():
    if not POSIX or ROOT:
        print("SKIP: an authors.json without access (POSIX permissions, not as root)")
        return
    s = Store()
    try:
        st = s.store
        for n, who in enumerate(("ann", "bob", "cy")):
            st.save(config_with(port=4001 + n), author={"user": who, "via": "web"})
        path = os.path.join(st.backup_dir, C.AUTHORS_FILE)
        os.chmod(path, 0)
        assert st.save(config_with(port=4010), author={"user": "eve", "via": "web"}) is True
        assert st.authors() == {}, "unknown while it can't be read"
        assert any("could not update who wrote" in line for line in s.logged), s.logged
        os.chmod(path, 0o600)
        assert sorted(a["user"] for a in st.authors().values()) == ["ann", "bob", "cy"]
    finally:
        s.close()
    print("authors.json that can't be read now: left as it is, logged  OK")


def _bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def test_outside_edits_in_other_encodings():
    text = json.dumps({"mappings": [{"id": "m1", "name": "Ba\u011fla"}],
                       "users": [{"username": "gone", "role": "viewer"}]},
                      ensure_ascii=False, indent=1).replace("\n", "\r\n")
    for encoding in ("cp1254", "utf-16"):
        s = Store()
        try:
            st, replaced = s.store, []
            st.on_replaced = replaced.append
            st.save(config_with(port=4001))
            s.write("config.json", text.encode(encoding))
            assert st.changed_on_disk() is not None
            assert st.backup_current() and st.save(config_with(port=4002)) is True, encoding
            assert st.load().mappings[0].network.port == 4002
            name = st.replaced_edit["backup"]
            assert replaced == [st.replaced_edit] and name in st.backup_names(), replaced
            assert _bytes(os.path.join(st.backup_dir, name)) == text.encode(encoding), \
                f"{encoding}: the edit's bytes were not kept"
            # it is no configuration: listed so, refused when read; saves go on next to it
            listed = {b["name"]: b for b in st.backups()}[name]
            assert listed["mappings"] is None and listed["size"], listed
            try:
                st.read_backup(name)
                raise AssertionError("read as text")
            except OSError as e:
                assert str(e) == "it is not UTF-8 text", e
            s.write("config.json", text.encode(encoding))
            assert st.backup_current()   # (the newest backup is that file now)
            assert st.save(config_with(port=4003), backup=False) is True
            assert st.save(config_with(port=4003)) is True
            # a start and a reload still refuse such a file
            s.write("config.json", text.encode(encoding))
            for read in (st.load, st.read_current):
                try:
                    read()
                    raise AssertionError(f"{encoding} was read")
                except UnicodeDecodeError:
                    pass
            if encoding == "cp1254":   # an account is taken out of such a backup too
                assert st.remove_account("gone") >= 1
                assert b"gone" not in _bytes(os.path.join(st.backup_dir, name))
                assert "Ba\u011fla".encode(encoding) in _bytes(os.path.join(st.backup_dir, name))
        finally:
            s.close()
    print("an edit saved in a Windows code page or UTF-16: the next save goes ahead and "
          "keeps its bytes  OK")


def test_text_utf8_cannot_carry():
    s = Store()
    try:
        st, cfg = s.store, config_with(port=4001)
        st.save(cfg)
        before = _bytes(st.path)
        cfg.oidc.client_id = "x\ud83d"   # (half an emoji: a JSON escape can send it)
        try:
            st.save(cfg)
            raise AssertionError("saved")
        except C.ConfigError as e:
            assert "oidc.client_id" in str(e) and "can't be stored" in str(e), e
        assert _bytes(st.path) == before and len(st.backup_names()) == 1
        assert not [n for n in os.listdir(s.dir) if n.endswith(".tmp")]
    finally:
        s.close()
    print("text UTF-8 can't carry: the save is refused with its place  OK")


def test_byte_order_mark():
    s = Store()
    try:
        st = s.store
        st.save(config_with(port=4001))
        text = json.dumps(config_with(port=4005).to_dict(), indent=2)
        s.write("config.json", b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode())
        assert st.changed_on_disk() is not None
        cfg = st.load()
        assert cfg.mappings[0].network.port == 4005 and st.matches(cfg)
        assert st.changed_on_disk() is None
        assert st.save(config_with(port=4006)) is True
        assert st.replaced_edit is None
        name = st.backup_names()[1]
        assert json.loads(st.read_backup(name))["mappings"][0]["network"]["port"] == 4005
        assert not _bytes(st.path).startswith(b"\xef")
    finally:
        s.close()
    print("config.json with a byte order mark: loaded, kept without it  OK")


def test_an_upgrade_alone_is_no_change():
    s = Store()
    try:
        st = s.store
        st.save(config_with(port=4001))
        doc = json.loads(_bytes(st.path))
        # as a release without these settings wrote it
        for gone in (("notifications", "email_method"), ("oidc", "allowed_domains")):
            del doc[gone[0]][gone[1]]
        del doc["mappings"][0]["options"]["break_ms"]

        def loaded(change=lambda d: None):
            d = json.loads(json.dumps(doc))
            change(d)
            s.write("config.json", json.dumps(d).encode())
            return st.load()
        assert st.matches(loaded())
        cfg = loaded()
        cfg.mappings[0].options.break_ms = 300
        assert not st.matches(cfg), "a new setting that is not at its default"
        cfg = loaded()
        cfg.mappings[0].network.port = 4002
        assert not st.matches(cfg)
        assert not st.matches(loaded(lambda d: d.update(not_a_setting=1)))
        assert not st.matches(loaded(lambda d: d.pop("secret_key"))), "made anew at each load"
    finally:
        s.close()
    print("an upgrade alone is no change: settings the file doesn't have yet, at their defaults  OK")


def test_outside_edit_that_cannot_be_read():
    if not POSIX or ROOT:
        print("SKIP: a config.json without access (POSIX permissions, not as root)")
        return
    s = Store()
    try:
        st, replaced = s.store, []
        st.on_replaced = replaced.append
        st.save(config_with(port=4001))
        # only the permissions of the file it wrote itself changed: nothing to keep
        os.chmod(st.path, 0)
        assert st.save(config_with(port=4002)) is True and st.replaced_edit is None

        def edit():
            s.write("new.json", b'{"edited": "by hand"}')
            os.chmod(os.path.join(s.dir, "new.json"), 0)
            os.replace(os.path.join(s.dir, "new.json"), st.path)
        edit()
        assert st.save(config_with(port=4003)) is True
        assert st.load().mappings[0].network.port == 4003
        aside = replaced[0]["backup"]
        assert aside.startswith("outside-edit-") and aside not in st.backup_names(), aside
        path = os.path.join(st.backup_dir, aside)
        assert any(path in line and "can't read it" in line for line in s.logged), s.logged
        os.chmod(path, 0o600)
        assert _bytes(path) == b'{"edited": "by hand"}'
        # it can't be moved: the save is refused, the edit stays in place
        edit()
        with mock.patch.object(st, "_set_aside", side_effect=PermissionError(13, "refused")):
            try:
                st.save(config_with(port=4004))
                raise AssertionError("saved over an edit it could not keep")
            except PermissionError:
                pass
        # config.json can't be written after the move: the edit is put back
        real = C.replace_when_free

        def refuse(src, dst, done=None):
            if dst == st.path:
                raise OSError(5, "refused")
            return real(src, dst, done)
        with mock.patch.object(C, "replace_when_free", refuse):
            try:
                st.save(config_with(port=4004))
                raise AssertionError("saved")
            except OSError as e:
                assert e.errno == 5, e
        os.chmod(st.path, 0o600)
        assert _bytes(st.path) == b'{"edited": "by hand"}'
        assert not [n for n in os.listdir(s.dir) if n.endswith(".tmp")]
    finally:
        s.close()
    print("an edit this account can't read: moved into backups/, logged and reported; a "
          "save that can't keep it is refused  OK")


def test_no_temporary_copies_left():
    s = Store()
    try:
        st = s.store
        st.save(config_with(port=4001))
        real = C.replace_when_free

        def refuse(src, dst, done=None):
            if os.path.dirname(dst) == st.backup_dir:
                raise PermissionError(13, "in use")
            return real(src, dst, done)
        with mock.patch.object(C, "replace_when_free", refuse):
            st.save(config_with(port=4002))
        assert any("could not keep a backup" in line for line in s.logged), s.logged

        def left():
            return sorted(n for d in (s.dir, st.backup_dir) for n in os.listdir(d)
                          if n.endswith(".tmp"))
        assert left() == [], left()
        # what an earlier release or a power cut left: gone at the next start, and with the
        # backups; one of a save under way and other files stay
        old = time.time() - 3600
        for sweep in (lambda: ConfigStore(st.path), st.delete_backups,
                      lambda: st.remove_account("nobody")):
            os.makedirs(st.backup_dir, exist_ok=True)
            for name in (".cfg.abcd_123.tmp", "backups/.bak.abcd_123.tmp"):
                path = s.write(name, "{}")
                os.utime(path, (old, old))
            young = s.write("backups/.bak.zzzzzzzz.tmp", "{}")
            sweep()
            assert ".bak.abcd_123.tmp" not in left() and ".bak.zzzzzzzz.tmp" in left(), left()
            os.remove(young)
        ConfigStore(st.path)
        assert left() == [], left()
    finally:
        s.close()
    print("a backup that can't be finished leaves no copy; old leftovers go  OK")


def test_run_state_save_over_text_that_is_no_json():
    s = Store()
    try:
        st = s.store
        st.save(config_with())
        broken = "{ this is no JSON"
        s.write("config.json", broken)
        newest = os.path.join(st.backup_dir, st.backup_names()[0])
        with open(newest, "w", encoding="utf-8") as fh:
            fh.write(broken)  # the newest backup is the file replaced, as after a start
        before = set(st.backup_names())
        assert st.save(config_with(), backup=False) is True
        after = st.backup_names()
        kept = [n for n in after if n in before]
        assert len(after) == len(before) + 1 and len(kept) == len(before), (before, after)
        with open(os.path.join(st.backup_dir, after[1]), encoding="utf-8") as fh:
            assert fh.read() == broken, "the file that is no JSON was not kept"
    finally:
        s.close()
    print("save(backup=False) over a config.json that is no JSON: kept as a backup  OK")


def test_remove_when_free_retries_then_raises():
    if not POSIX or ROOT:
        print("SKIP: a removal the folder refuses (POSIX permissions, not as root)")
        return
    d = tempfile.mkdtemp(prefix="s2n_rm_")
    path = os.path.join(d, "f")
    with open(path, "w") as fh:
        fh.write("x")
    os.chmod(d, 0o500)
    saved = C.REPLACE_WAIT_S
    try:
        C.REPLACE_WAIT_S = 0.3  # (as on Windows, where a reader holds it for a moment)
        t0 = time.monotonic()
        try:
            C.remove_when_free(path)
            raise AssertionError("a refused removal reported success")
        except PermissionError:
            pass
        assert time.monotonic() - t0 >= 0.25, "it gave up without trying again"
        assert os.path.exists(path)
        C.REPLACE_WAIT_S = 0.0
        try:
            C.remove_when_free(path)
            raise AssertionError("a refused removal reported success")
        except PermissionError:
            pass
        C.remove_when_free(os.path.join(d, "never-there"))  # gone already: fine
    finally:
        C.REPLACE_WAIT_S = saved
        os.chmod(d, 0o700)
        shutil.rmtree(d, ignore_errors=True)
    # a folder that is not there: nothing to make durable, no exception
    C._fsync_dir(os.path.join(d, "gone"))
    print("remove_when_free: tried again while refused, then PermissionError; a missing "
          "file is fine  OK")


def test_small_readers():
    # a whole number too large for any float, for a float setting: refused by an edit
    m = MappingConfig.from_dict({"name": "m", "serial": {"port": "/dev/ttyS1"},
                                 "network": {"port_linger_s": 10 ** 400}})
    note = next(n for n in m.input_notes if n.path == "network.port_linger_s")
    assert note.kind == "invalid" and m.network.port_linger_s == 2.0, note
    try:
        m.validate_input()
        raise AssertionError("an edit took 10**400 seconds")
    except C.ConfigError as e:
        assert "network.port_linger_s" in str(e) and "a finite number" in str(e), e
    assert C.FieldNote("x.y", "unknown").text() == \
        "x.y is not a setting of this version and is ignored"
    # values JSON can't write still make a message
    said = []
    C.FleetSettings.from_dict({"nodes": [object()]}, said)
    assert said and "<object object at" in said[0] and "is not an object" in said[0], said
    # addresses: a port that is none, digits of another script
    assert "is not an http:// or https:// address of a node" in \
        C.fleet_url_problem("https://node:99999")
    assert C.proxy_entry_problem("１０.0.0.1") is not None
    assert C.proxy_entry_problem("10.0.0.0/8") is None
    assert C.ArchiveSettings.from_dict(None).empty()
    # a backup key that is one is kept (only its shape is checked here)
    from ser2netweb.history.archive import crypto
    secret = {"v": crypto.SECRET_VERSION, "kdf": "scrypt", "salt": "00" * crypto.SALT_LEN,
              "log2_n": crypto.LOG2_N_RANGE[0], "r": crypto.R, "p": crypto.P,
              "public": "11" * crypto.KEY_LEN, "auth": "22" * crypto.KEY_LEN}
    said = []
    assert C.ArchiveSettings.from_dict({"backup_secret": secret}, said).backup_secret == secret
    assert said == [], said
    # an archive folder whose path can't be resolved (a loop of symbolic links; on POSIX a
    # NUL in it, which Windows' realpath leaves as it is): refused, not an exception
    loop = OSError(getattr(errno, "ELOOP", 40), "Too many levels of symbolic links")
    with mock.patch.object(C, "archive_folder_key", side_effect=loop):
        why = C.archive_folder_refused(os.path.join(os.sep, "srv", "loop"),
                                       [os.path.join(os.sep, "srv")], "test")
    assert why and "is not in the folders archive destinations may use" in why, why
    if os.name == "posix":
        why = C.archive_folder_refused("/srv/arch\x00ive", ["/srv"], "test")
        assert why and "is not in the folders archive destinations may use" in why, why
    # a content rule switched on by a model built in code with text
    rule = C.ContentRule(name="r", pattern="x")
    rule.enabled = "yes"
    assert C.content_rule_problem(rule) == "enabled must be true or false"
    # unit maps as stored: "2.0" is 2, "inf" / "x" / 1000 are left out
    opts = C.MappingOptions()
    opts.modbus_unit_map = {"2.0": 3, "inf": 4, "x": 5, "1e3": 6, 7.0: 8, " 9 ": 9, "2.5": 1}
    assert C.modbus_unit_map(opts) == {2: 3, 7: 8, 9: 9}, C.modbus_unit_map(opts)
    # TLS file errors as the UI says them
    from ser2netweb.engine.tls import TlsFileError
    assert C.tls_file_message(TlsFileError("no_cert", "x")) == \
        "Enable TLS requires both a certificate and a key."
    assert C.tls_file_message(TlsFileError("odd", "the log's text")) == "the log's text"
    # ids derived for what has none; a document that is no object has nothing to fill
    doc = {"mappings": [{"name": "a"}, {"name": "a"}, {"id": "keep", "name": "b"}]}
    assert C.fill_missing_ids(doc) is True
    ids = [m["id"] for m in doc["mappings"]]
    assert ids[2] == "keep" and len(set(ids)) == 3, ids
    again = {"mappings": [{"name": "a"}, {"name": "a"}, {"id": "keep", "name": "b"}]}
    C.fill_missing_ids(again)
    assert [m["id"] for m in again["mappings"]] == ids, "a reading derived other ids"
    assert C.fill_missing_ids(["not", "an", "object"]) is False
    # a stored time that is true is no time
    cfg = AppConfig.from_dict({"users": [{"username": "a", "password_hash": "x"}],
                               "personal_tokens": [{"sha256": "ab" * 32, "user": "a",
                                                    "name": "t", "role": "viewer",
                                                    "created": True, "expires": "never"}]})
    t = cfg.personal_tokens[0]
    assert (t.created, t.expires) == (0.0, 0.0), (t.created, t.expires)
    print("small readers: 10**400 for a float, values JSON can't write, odd addresses, a "
          "backup key, archive folders, content rules, unit maps, TLS messages, times  OK")


def test_external_names_and_key_reuse():
    cfg = AppConfig()
    for bad in ("", "(no login)", "api-token:x", "a‮b"):
        try:
            cfg.upsert_external_user(bad, "viewer", "ldap")
            raise AssertionError(f"{bad!r} became an account")
        except C.AccountNameError as e:
            assert str(e), bad
    assert cfg.users == []
    u = cfg.upsert_external_user("DOMAIN\\ann", "operator", "ldap")
    assert u.username == "DOMAIN\\ann" and u.source == "ldap" and u.role == "operator"
    # a mapping's TLS key next to the admin UI's: missing files are not "the same file"
    d = tempfile.mkdtemp(prefix="s2n_tls_")
    try:
        cfg.admin_ui.tls_cert = os.path.join(d, "admin-cert.pem")
        cfg.admin_ui.tls_key = os.path.join(d, "admin-key.pem")
        m = MappingConfig.from_dict({"name": "t", "serial": {"port": "/dev/ttyS1"},
                                     "network": {"tls": True,
                                                 "tls_cert": os.path.join(d, "c.pem"),
                                                 "tls_key": os.path.join(d, "k.pem")}})
        assert cfg.admin_key_reuse(m) == ""
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("LDAP/OIDC names that can't be accounts; a TLS key compared with missing files  OK")


def test_ports_next_to_odd_addresses():
    cfg = AppConfig.from_dict({"pools": [{"name": "p", "port": 6000}]})
    udp = MappingConfig.from_dict({"name": "u", "serial": {"port": "/dev/ttyS1"},
                                   "network": {"mode": "udp", "port": 6000}})
    client = MappingConfig.from_dict({"name": "c", "serial": {"port": "/dev/ttyS2"},
                                      "network": {"mode": "client", "remote_host": "h",
                                                  "remote_port": 1}})
    assert cfg.pool_port_conflict(udp) == "" and cfg.pool_port_conflict(client) == ""
    assert cfg.can_port_conflict(client) == ""
    # the cluster's discovery port as a model built in code may hold: nothing compared
    cfg.cluster = C.ClusterSettings(enabled=True, key="k", discovery=True,
                                    discovery_port="many")
    assert cfg.own_port_conflict(udp) == ""
    assert cfg._can_clashes() == []
    # a pool on a bind IP that is no address: compared as text only
    pool_a = C.PortPool(name="a", bind_ip="not-ip", port=6100)
    assert C._listens_wider("not-ip", "127.0.0.1") is False
    assert C._ip_overlaps("not-ip", "0.0.0.0") is False and C._ip_overlaps("x", "x") is True
    member = MappingConfig.from_dict({"name": "m", "serial": {"port": "/dev/ttyS3"},
                                      "network": {"bind_ip": "127.0.0.1", "port": 4001,
                                                  "pool": "a"}})
    cfg2 = AppConfig(pools=[pool_a], mappings=[member])
    assert cfg2.pool_exposures() == [], cfg2.pool_exposures()
    print("ports: pools vs UDP / connect-out, discovery port that is none, odd bind IPs  OK")


def test_config_json_that_is_no_object():
    """[], null, 0, false or a list of pairs is no configuration: the start stops with one
    line, as a reload refuses it, and the file is never replaced by an empty one (it was
    read as a configuration without accounts and saved over itself)."""
    from ser2netweb import accounts, runtime
    for text in ("[]", "null", "0", "false",
                 '[["users", [{"username": "x", "role": "admin"}]]]'):
        d = tempfile.mkdtemp(prefix="s2n_noobj_")
        try:
            path = os.path.join(d, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            try:
                ConfigStore(path).load()
                raise AssertionError(f"{text!r} loaded as a configuration")
            except ValueError as e:
                assert str(e) == "not a JSON object", e
            saved = {k: os.environ.get(k) for k in ("SER2NETWEB_BIND_IP", "SER2NETWEB_PORT")}
            os.environ.update(SER2NETWEB_BIND_IP="127.0.0.1", SER2NETWEB_PORT="8080")
            try:
                runtime.prepare_config(path)
                raise AssertionError(f"a start took {text!r}")
            except SystemExit as e:
                assert e.code == (f"ser2netweb: {path} is not a valid configuration (not a "
                                  "JSON object) — fix it"), e.code
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            # an account command without a running instance refuses it as well
            try:
                accounts.apply_here({"action": "sign_out_all"}, path)
                raise AssertionError(f"an account command rewrote {text!r}")
            except accounts.AccountError as e:
                assert str(e) == f"cannot read {path}: not a JSON object", e
            with open(path, encoding="utf-8") as fh:
                assert fh.read() == text, "the file was replaced"
            assert not os.path.exists(os.path.join(d, "backups")), "nothing was saved"
        finally:
            shutil.rmtree(d, ignore_errors=True)
    print("config.json that is no object ([], null, 0, false, pairs): a start stops with one "
          "line, an account command refuses it, the file stays as it is  OK")


def main():
    test_changed_on_disk_edges()
    test_odd_entries_in_backups()
    test_authors_file_edges()
    test_authors_that_cannot_be_read()
    test_outside_edits_in_other_encodings()
    test_byte_order_mark()
    test_an_upgrade_alone_is_no_change()
    test_text_utf8_cannot_carry()
    test_outside_edit_that_cannot_be_read()
    test_no_temporary_copies_left()
    test_run_state_save_over_text_that_is_no_json()
    test_remove_when_free_retries_then_raises()
    test_small_readers()
    test_external_names_and_key_reuse()
    test_ports_next_to_odd_addresses()
    test_config_json_that_is_no_object()
    print("\nPASS: config.json's store at its edges; small readers of config.py")


if __name__ == "__main__":
    main()
