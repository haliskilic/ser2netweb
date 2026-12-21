"""Keep a version of the configuration (3.9.0: ser2netweb/kept.py, ConfigStore.keep).

  * the store: a kept backup is never pruned, by the newest BACKUPS_KEPT (and it doesn't
    count toward them: 50 others stay) nor by age (nor counted among the newest
    BACKUPS_MIN_KEPT); at most KEPT_MAX (the 11th refused, a kept one's note changed at the
    limit); the note (at most 200 characters, one line of plain text, may be empty);
    deleting a kept backup is refused until it is released, deleting all leaves the kept
    ones (and who wrote them); taking a deleted account out of every backup keeps the
    mark (remove_keeper takes the account out of who kept it); identical content is not
    written again (the mark stays), a start or stop after keeping the newest backup writes
    a backup of its own instead of replacing the kept one; entries of backups that are
    gone are dropped;
  * a kept.json that can't be read (truncated, empty, Latin-1, no object, nested too deep,
    a folder in its place) is never taken for "nothing kept": nothing is pruned (by count,
    by age, in place) or deleted, keeping, releasing and an account's removal are refused
    and the file stays as it is, logged once; a backups folder that can't be listed for a
    moment changes neither kept.json nor authors.json and deletes nothing; Keep racing
    saves that prune (threads) never reports a backup kept that then goes; age pruning
    through AppState.run_retention leaves the kept one; the warning reaches a log set after
    a start-up save; a time out of range in kept.json or authors.json reads as unknown (no
    500); who kept a version is offered for removal only when it is an account's name;
  * a kept version written before 3.8.0 notes what its upgrade's save said ("upgrade_used")
    and reads, lists and restores the same once that save is pruned (by count, by age, by
    Delete all): U-Boot where the traces went, none where the bootloader was used only
    after; keeping it while that save can't be read is refused (409 unreadable); an
    upgrade_used of another shape is ignored;
  * a downgrade: v3.8.0's and v3.7.2's own ConfigStore (`git archive`, in a child process)
    saves next to kept.json without a complaint, leaves the file as it is and prunes the
    kept backup as any other (the guide's downgrade note); the store here then drops its
    entry;
  * the REST API (feature config-keep, openapi.json): PUT / DELETE
    /config/versions/{version}/keep take an admin token (403 operator and viewer), 400 for
    a bad body or note, 404 for an id that is no backup, 409 kept_limit and
    kept_unreadable; audited
    (api_config_version_keep / api_config_version_release); GET /config/versions shows
    the mark and note to every token, who and when to operator and admin tokens;
  * the page (/changes): the mark and the note for every role, who kept it for operators
    and admins, Keep… / Edit note… / Stop keeping for admins only (Post/Redirect/Get, CSRF,
    audited config_version_keep / config_version_release); Settings -> Configuration
    backups: the mark, no Delete for a kept one (a POST is refused), Delete all leaves it,
    the retention text; a deleted account removed from the backups keeps the mark, and a
    name only kept.json still holds is offered and taken out (audited); an unreadable
    kept.json is told to admins on both pages (REST: kept_unreadable); Edit note… of a
    version released meanwhile is refused; an account removal whose kept.json part fails
    is done for the backups, logged, audited and told; "(no login)" is no account; a
    backup nested too deep can't be restored and says so; Turkish texts.
No sockets: the app runs in this process (tests/_asgi.py); the mappings stay disabled.

Run: python3 tests/config/test_change_history_keep.py
"""
from __future__ import annotations

import html
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header
from tests.config.test_change_history import (
    ADMIN_T, CSRF, OP_T, PW, VIEW_T, Client, at, audit, config, run,
)

from ser2netweb import changes, kept
from ser2netweb import config as C
from ser2netweb.config import AppConfig, ConfigStore
from ser2netweb.web.api import API_FEATURES, openapi_spec
from ser2netweb.web.auth import hash_password

T0 = 1_800_000_000.0   # (2027-01-15 08:00 UTC)


def _store() -> tuple[str, ConfigStore]:
    d = tempfile.mkdtemp(prefix="s2n_keep_")
    store = ConfigStore(os.path.join(d, "config.json"))
    store.log = lambda msg: logged.append(msg)
    return d, store


logged: list[str] = []


def _saves(store: ConfigStore, cfg: AppConfig, first: int, last: int, **author) -> None:
    """Saves first..last-1, each a minute after T0 + its number, each another version."""
    for i in range(first, last):
        at(T0 + i * 60)
        cfg.trace_max_age_days = i
        store.save(cfg, author=author or None)
    at(None)


def _kept_file(store: ConfigStore) -> dict:
    with open(os.path.join(store.backup_dir, C.KEPT_FILE), encoding="utf-8") as fh:
        return json.load(fh)


# ------------------------------------------------------------------ the store
def test_store() -> None:
    d, store = _store()
    try:
        cfg = AppConfig()
        _saves(store, cfg, 1, 4, user="ann", via="web")
        names = store.backup_names()
        oldest = names[-1]
        entry, changed = store.keep(oldest, "  before the firmware update  ", "ann")
        assert changed and entry["note"] == "before the firmware update" and \
            entry["by"] == "ann" and entry["time"] > 0, entry
        assert store.keep(oldest, "before the firmware update", "bob") == (entry, False), \
            "kept with that note already: nothing changes (who and when stay)"
        assert _kept_file(store) == {oldest: entry}
        assert [b["kept"] for b in store.backups()] == [None, None, entry]

        # never pruned by count, and it doesn't count: 50 others stay
        _saves(store, cfg, 4, 4 + C.BACKUPS_KEPT + 5)
        names = store.backup_names()
        assert oldest in names and len(names) == C.BACKUPS_KEPT + 1, len(names)
        # nor by age, nor counted among the newest BACKUPS_MIN_KEPT
        gone = store.prune_backups(3600.0, T0 + 10 ** 7)
        names = store.backup_names()
        assert len(gone) == C.BACKUPS_KEPT - C.BACKUPS_MIN_KEPT and oldest in names and \
            len(names) == C.BACKUPS_MIN_KEPT + 1, (len(gone), names)
        print("store: a kept backup is pruned neither by count (50 others stay) nor by age "
              f"(the newest {C.BACKUPS_MIN_KEPT} others stay too)  OK")

        # the note
        for bad in ("x" * (C.KEEP_NOTE_MAX + 1), "two\nlines", "tab\there", "nul\0",
                    "\ud800", "bidi \u202egnirts\u202c", "zero\u200bwidth", "line\u2028two",
                    5, None):
            try:
                store.keep(names[0], bad, "ann")   # type: ignore[arg-type]
                raise AssertionError(f"note {bad!r} taken")
            except C.ConfigError as e:
                assert not isinstance(e, (C.NoSuchBackup, C.KeptLimit)), (bad, e)
        for bad in ("live", "default", "config-20000101T000000Z.json", "../config.json",
                    C.KEPT_FILE, ""):
            for call in (lambda n: store.keep(n, "", "ann"), store.release,
                         store.delete_backup):
                try:
                    call(bad)
                    raise AssertionError(f"{bad!r} taken")
                except C.NoSuchBackup:
                    pass
        assert store.kept() == {oldest: entry}
        assert store.keep(names[0], "  " + "\U0001F600" * C.KEEP_NOTE_MAX + "  ", "ann")[1]
        assert store.release(names[0])
        print("store: a note is one line of plain text of at most 200 characters (no control "
              "or format characters); only backups are kept  OK")

        # at most KEPT_MAX
        _saves(store, cfg, 100, 100 + C.KEPT_MAX + 2)
        names = store.backup_names()
        for name in names[:C.KEPT_MAX - 1]:
            assert store.keep(name, f"note {name}", "ann")[1]
        assert len(store.kept()) == C.KEPT_MAX
        try:
            store.keep(names[C.KEPT_MAX], "", "ann")
            raise AssertionError("an 11th kept")
        except C.KeptLimit as e:
            assert "10 versions are kept already" in str(e), e
        entry2, changed = store.keep(names[0], "another note", "bob")
        assert changed and entry2["by"] == "bob" and store.kept()[names[0]] == entry2, \
            "a kept one's note changes at the limit"
        assert store.release(names[0]) and not store.release(names[0])
        assert store.keep(names[C.KEPT_MAX], "", "ann")[1] and len(store.kept()) == C.KEPT_MAX
        for name in list(store.kept()):
            if name != oldest:
                assert store.release(name)
        assert store.kept() == {oldest: entry}
        print(f"store: at most {C.KEPT_MAX} kept (the next refused, a kept one's note "
              "changed); released  OK")

        # deleting: refused for a kept one, all but the kept ones
        try:
            store.delete_backup(oldest)
            raise AssertionError("a kept backup deleted")
        except C.KeptBackup as e:
            assert "stop keeping it under Change history first" in str(e), e
        n = len(store.backup_names())
        assert store.delete_backups() == n - 1 and store.backup_names() == [oldest]
        assert set(store.authors()) == {oldest}, "who wrote the kept one stays"
        assert store.kept() == {oldest: entry}
        assert store.release(oldest) and store.delete_backups() == 1
        assert sorted(os.listdir(store.backup_dir)) == [], os.listdir(store.backup_dir)
        print("store: a kept backup can't be deleted until released; deleting all leaves "
              "the kept ones and who wrote them  OK")
    finally:
        at(None)
        shutil.rmtree(d, ignore_errors=True)


def test_store_rewrites() -> None:
    """Identical content, start / stop, an account removed, a backup gone, kept.json that
    can't be read."""
    d, store = _store()
    try:
        cfg = AppConfig.from_dict({"users": [
            {"username": "ann", "password_hash": "x", "role": "admin"},
            {"username": "Bob", "password_hash": "y", "role": "admin"}],
            "mappings": [{"id": "a00000000001", "name": "alpha", "enabled": False,
                          "serial": {"port": "/dev/s2n-k"},
                          "network": {"bind_ip": "127.0.0.1", "port": 45231}}]})
        _saves(store, cfg, 1, 3, user="ann", via="web")
        newest = store.backup_names()[0]
        with open(os.path.join(store.backup_dir, newest), encoding="utf-8") as fh:
            text = fh.read()
        store.keep(newest, "known good", "bob (token:ci)")
        # the same content again: no new backup, the mark stays
        at(T0 + 3600)
        store.save(cfg)
        store.backup_current()
        assert store.backup_names()[0] == newest and newest in store.kept()
        # a start: the newest is not replaced in place while it is kept
        cfg.mappings[0].enabled = True
        store.save(cfg, backup=False, author={"user": "ann", "via": "web"})
        names = store.backup_names()
        assert names[1] == newest and newest in store.kept() and len(names) == 3, names
        with open(os.path.join(store.backup_dir, newest), encoding="utf-8") as fh:
            assert fh.read() == text, "the kept version is as it was kept"
        # ... the next stop replaces the new one as before
        cfg.mappings[0].enabled = False
        at(T0 + 3700)
        store.save(cfg, backup=False, author={"user": "ann", "via": "web"})
        assert len(store.backup_names()) == 3 and store.backup_names()[1] == newest
        at(None)
        print("store: identical content keeps the mark; a start or stop writes a backup of "
              "its own instead of replacing a kept newest one  OK")

        # an account taken out of every backup: the backup stays kept, rewritten; who kept
        # it (Bob's token) goes from the mark (remove_keeper), the note stays
        assert store.keepers() == {"bob"}
        assert store.remove_account("Bob") == 3 and store.kept()[newest]["by"] == "bob (token:ci)"
        assert store.remove_keeper("Bob") == 1 and store.remove_keeper("Bob") == 0
        assert store.keepers() == set()
        entry = store.kept()[newest]
        assert entry["by"] == "" and entry["note"] == "known good", entry
        with open(os.path.join(store.backup_dir, newest), encoding="utf-8") as fh:
            assert "Bob" not in fh.read()
        print("store: a deleted account taken out of the backups keeps the mark and its "
              "note; who kept it goes  OK")

        # a backup gone by hand (an older release pruned it): its entry is dropped
        other = store.backup_names()[-1]
        store.keep(other, "", "ann")
        os.remove(os.path.join(store.backup_dir, other))
        assert set(store.kept()) == {newest} and other in _kept_file(store)
        store.release(newest)
        assert not os.path.exists(os.path.join(store.backup_dir, C.KEPT_FILE)), \
            "an entry of a backup that is gone goes at the next write"
        store.keep(newest, "again", "ann")
        # an entry of another shape (edited by hand): still kept, without a note
        with open(os.path.join(store.backup_dir, C.KEPT_FILE), "w", encoding="utf-8") as fh:
            json.dump({newest: "x", "../config.json": {"note": "t"}}, fh)
        assert store.kept() == {newest: {"note": "", "by": "", "time": None}}
        assert next(b["kept"] for b in store.backups() if b["name"] == newest) == \
            {"note": "", "by": "", "time": None}
        print("store: entries of backups that are gone are dropped; one of another shape "
              "still marks its backup  OK")
    finally:
        at(None)
        shutil.rmtree(d, ignore_errors=True)


def _refused(call, kind=C.KeptUnreadable) -> str:
    try:
        call()
    except kind as e:
        return str(e)
    raise AssertionError(f"{call} went ahead")


def test_store_unreadable() -> None:
    """A kept.json that can't be read is never taken for "nothing kept"."""
    kept_max = C.BACKUPS_KEPT
    C.BACKUPS_KEPT = 3   # (each save prunes: as with 50, sooner)
    shapes = {"truncated": None, "empty": b"", "latin-1": None, "no object": b"[1, 2]",
              "nested too deep": b"[" * 100000 + b"]" * 100000, "a folder": None}
    try:
        for label, content in shapes.items():
            d, store = _store()
            try:
                cfg = AppConfig.from_dict({"mappings": [
                    {"id": "a00000000001", "name": "alpha", "enabled": False,
                     "serial": {"port": "/dev/s2n-k"},
                     "network": {"bind_ip": "127.0.0.1", "port": 45232}}]})
                _saves(store, cfg, 1, 4)
                oldest = store.backup_names()[-1]
                store.keep(oldest, "golden \u00e9", "ann")
                _saves(store, cfg, 4, 7)
                path = os.path.join(store.backup_dir, C.KEPT_FILE)
                with open(path, "rb") as fh:
                    raw = fh.read()
                if label == "a folder":
                    os.remove(path)
                    os.makedirs(path)
                else:
                    if label == "truncated":
                        content = raw[:len(raw) // 2]
                    elif label == "latin-1":
                        content = raw.decode("utf-8").encode("latin-1")
                    with open(path, "wb") as fh:
                        fh.write(content)
                logged.clear()
                names = store.backup_names()
                assert oldest in names and len(names) == 4, (label, names)
                # no pruning: by count, by age; no update in place
                _saves(store, cfg, 7, 9)
                assert set(names) <= set(store.backup_names()), label
                assert store.prune_backups(1.0, T0 + 10 ** 8) == [], label
                cfg.mappings[0].enabled = True
                n = len(store.backup_names())
                store.save(cfg, backup=False)
                assert len(store.backup_names()) == n + 1, f"{label}: replaced in place"
                cfg.mappings[0].enabled = False
                # nothing deleted, kept, released or rewritten
                problem = store.kept_problem()
                assert problem and "backups/kept.json can’t be read: fix or remove it" in \
                    problem.replace(os.sep, "/"), (label, problem)
                for call in (store.delete_backups, lambda: store.delete_backup(names[0]),
                             lambda: store.keep(names[0], "", "ann"),
                             lambda: store.release(oldest),
                             lambda: store.remove_account("ann"),
                             lambda: store.remove_keeper("ann")):
                    assert _refused(call) == problem, label
                assert set(names) <= set(store.backup_names()), label
                if label != "a folder":
                    with open(path, "rb") as fh:
                        assert fh.read() == content, f"{label}: kept.json rewritten"
                assert store.kept() == {} and [b["kept"] for b in store.backups()] == \
                    [None] * len(store.backup_names())
                warned = [m for m in logged if "kept.json can't be read" in m]
                assert len(warned) == 1 and path in warned[0], (label, logged)
                # fixed (removed here): pruning goes on, and the mark can be set again
                if label == "a folder":
                    os.rmdir(path)
                else:
                    os.remove(path)
                assert store.kept_problem() is None
                _saves(store, cfg, 9, 10)
                assert len(store.backup_names()) == C.BACKUPS_KEPT, label
            finally:
                shutil.rmtree(d, ignore_errors=True)
        print("store: a kept.json that can't be read (" + ", ".join(shapes) + ") stops "
              "pruning by count, by age and in place, refuses deleting, keeping, releasing "
              "and an account's removal, stays as it is; logged once  OK")
    finally:
        C.BACKUPS_KEPT = kept_max
        at(None)


def test_listing_failure() -> None:
    """backups/ can't be listed for a moment: neither kept.json nor authors.json is taken
    for "every backup is gone", and nothing is deleted."""
    d, store = _store()
    real = os.listdir
    try:
        cfg = AppConfig()
        _saves(store, cfg, 1, 5, user="ann", via="web")
        names = store.backup_names()
        store.keep(names[-1], "a", "ann")
        store.keep(names[-2], "b", "bob")
        files = {}
        for name in (C.KEPT_FILE, C.AUTHORS_FILE):
            with open(os.path.join(store.backup_dir, name), "rb") as fh:
                files[name] = fh.read()

        def listdir(path="."):
            if os.path.abspath(path) == os.path.abspath(store.backup_dir):
                raise PermissionError(13, "Permission denied", path)
            return real(path)
        os.listdir = listdir
        try:
            for call in (store.delete_backups, lambda: store.remove_keeper("bob"),
                         lambda: store._write_kept(lambda k: k)):
                _refused(call, OSError)
            assert store._rewrite_authors(lambda k: k, "test") == 0
            assert any("could not update who wrote" in m for m in logged)
            assert store.prune_backups(1.0, T0 + 10 ** 8) == []
        finally:
            os.listdir = real
        assert store.backup_names() == names
        for name, data in files.items():
            with open(os.path.join(store.backup_dir, name), "rb") as fh:
                assert fh.read() == data, f"{name} changed"
        print("store: a backups folder that can't be listed for a moment changes neither "
              "kept.json nor authors.json and deletes nothing  OK")
    finally:
        os.listdir = real
        shutil.rmtree(d, ignore_errors=True)


def test_keep_races_pruning() -> None:
    """Keep of the backup the next save prunes, from another thread: a version reported
    kept is never the one that goes."""
    kept_max = C.BACKUPS_KEPT
    C.BACKUPS_KEPT = 3
    d, store = _store()
    try:
        cfg = AppConfig()
        _saves(store, cfg, 1, 4)
        done = threading.Event()
        kept_ok: list[str] = []
        errors: list[BaseException] = []

        def saver() -> None:
            try:
                for i in range(10, 90):
                    cfg.trace_max_age_days = i
                    store.save(cfg)
            except BaseException as e:   # (said below)
                errors.append(e)
            finally:
                done.set()

        def keeper() -> None:
            while not done.is_set() and len(kept_ok) < C.KEPT_MAX:
                unkept = [n for n in store.backup_names() if n not in kept_ok]
                if not unkept:
                    continue
                try:
                    if store.keep(unkept[-1], "", "ann")[1]:
                        kept_ok.append(unkept[-1])
                except C.NoSuchBackup:
                    pass   # (pruned first: fine)
                except BaseException as e:
                    errors.append(e)
                    return
        threads = [threading.Thread(target=saver), threading.Thread(target=keeper)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert not errors, errors
        assert kept_ok, "nothing kept while saving"
        names = store.backup_names()
        assert all(n in names for n in kept_ok) and set(store.kept()) == set(kept_ok), \
            (kept_ok, names)
        assert len([n for n in names if n not in kept_ok]) <= C.BACKUPS_KEPT
        print(f"store: Keep racing saves that prune ({len(kept_ok)} kept): each one reported "
              "kept stays  OK")
    finally:
        C.BACKUPS_KEPT = kept_max
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ back to 3.8.0, 3.7.2
TAGS = ("v3.8.0", "v3.7.2")
CHILD = r"""
import json, os, sys, time
root, data, first, version = sys.argv[1:5]
sys.path.insert(0, root)
import ser2netweb
assert ser2netweb.__version__ == version, ser2netweb.__version__
from ser2netweb import config as C
assert not hasattr(C, "KEPT_FILE")
store = C.ConfigStore(os.path.join(data, "config.json"))
cfg = store.load()
for i in range(int(first), int(first) + 3):
    C.now = lambda i=i: 1_800_000_000.0 + i * 60
    cfg.trace_max_age_days = i
    store.save(cfg)
print(json.dumps({"names": store.backup_names()}))
"""


def test_downgrade() -> None:
    for tag in TAGS:
        _downgrade(tag)


def _downgrade(tag: str) -> None:
    from tests.config.test_upgrade_from_3_7 import _git, child_env, unpack
    version = tag[1:]
    if _git("cat-file", "-e", f"{tag}:ser2netweb").returncode != 0:
        shallow = _git("rev-parse", "--is-shallow-repository").stdout.strip() == "true"
        _git("fetch", *(["--depth=1"] if shallow else []), "origin", "tag", tag, timeout=60)
    if _git("cat-file", "-e", f"{tag}:ser2netweb").returncode != 0:
        assert not os.environ.get("CI"), f"CI: the tag {tag} could not be had"
        print(f"downgrade: skipped (no {tag} tag here, and it could not be fetched)")
        return
    tmp = tempfile.mkdtemp(prefix="s2n_keepdown_")
    try:
        code = os.path.join(tmp, "code")
        os.makedirs(code)
        unpack(subprocess.run(["git", "archive", tag, "ser2netweb"], cwd=_root(), check=True,
                              capture_output=True).stdout, code)
        data = os.path.join(tmp, "data")
        store = ConfigStore(os.path.join(data, "config.json"))
        cfg = AppConfig()
        _saves(store, cfg, 1, 1 + C.BACKUPS_KEPT)   # (as many as the older one keeps)
        oldest = store.backup_names()[-1]
        store.keep(oldest, "kept in 3.9", "ann")
        before = _kept_file(store)
        res = subprocess.run([sys.executable, "-c", CHILD, code, data, "1000", version],
                             cwd=tmp, capture_output=True, text=True, encoding="utf-8",
                             timeout=120, env=child_env())
        assert res.returncode == 0, f"the {version} child failed: {res.stderr[-1500:]}"
        names = json.loads(res.stdout.strip().splitlines()[-1])["names"]
        assert len(names) == C.BACKUPS_KEPT and oldest not in names, \
            f"{version} prunes as before: the kept backup goes too (the guide says so)"
        assert _kept_file(store) == before, f"{version} leaves kept.json as it is"
        store2 = ConfigStore(os.path.join(data, "config.json"))
        assert store2.kept() == {} and store2.load().trace_max_age_days == 1002
        store2.keep(names[0], "", "ann")
        assert set(_kept_file(store2)) == {names[0]}, "the entry of the pruned one is dropped"
        print(f"downgrade: {version}'s store saves next to kept.json, leaves it as it is and "
              "prunes the kept backup as any other; back here its entry is dropped  OK")
    finally:
        at(None)
        shutil.rmtree(tmp, ignore_errors=True)


def _root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ------------------------------------------------------------------ REST and pages
def test_retention() -> None:
    """Age pruning as the hourly maintenance runs it (AppState.run_retention)."""
    try:
        with App(config(log_max_age_days=30)) as a:
            old = time.time() - 400 * 86400
            for i in range(8):
                at(old + i * 60)
                a.state.config.trace_max_age_days = i + 1
                run(a, a.state.write_config())
            at(None)
            names = a.state.store.backup_names()
            assert len(names) == 8, names
            a.state.store.keep(names[-1], "the first one", "admin")
            run(a, a.state.run_retention())
            assert a.state.store.backup_names() == \
                names[:C.BACKUPS_MIN_KEPT] + [names[-1]], a.state.store.backup_names()
            assert any("configuration backup(s) older than 30 days" in m for m in a.lines)
        print(f"retention: the hourly age pruning leaves the kept version (and the newest "
              f"{C.BACKUPS_MIN_KEPT} others)  OK")
    finally:
        at(None)


def _backups(a: App, n: int) -> list[str]:
    """n versions saved (a minute apart, an hour ago), newest first."""
    for i in range(n):
        at(time.time() - 3600 + i * 60)
        a.state.config.trace_max_age_days = i + 1
        run(a, a.state.write_config())
    at(None)
    return a.state.store.backup_names()


def test_rest() -> None:
    try:
        with App(config()) as a:
            names = _backups(a, C.KEPT_MAX + 2)
            view, op, admin = Client(a, VIEW_T), Client(a, OP_T), Client(a, ADMIN_T)
            path = f"/api/v1/config/versions/{names[1]}/keep"
            for client in (view, op):
                for method in ("PUT", "DELETE"):
                    st, out, _h = client.call(method, path, {"note": "x"})
                    assert st == 403 and out["error"] == "forbidden", (method, st, out)
            assert a.state.store.kept() == {}
            for body, code, error in ((b"not json", 400, "invalid_json"),
                                      ([1], 400, "invalid_json"),
                                      ({"note": "x", "x": 1}, 400, "invalid_request"),
                                      ({"note": 5}, 400, "invalid_request"),
                                      ({"note": "x" * 201}, 400, "validation"),
                                      ({"note": "a\nb"}, 400, "validation"),
                                      ({"note": "safe \u202egnirts\u202c"}, 400,
                                       "validation"),
                                      ({"note": "zero\u200bwidth"}, 400, "validation")):
                st, out, _h = (_raw(a, "PUT", path, body) if isinstance(body, bytes)
                               else admin.call("PUT", path, body))
                assert st == code and out["error"] == error, (body, st, out)
            for bad in ("live", "default", "config-20000101T000000Z.json"):
                for method in ("PUT", "DELETE"):
                    st, out, _h = admin.call(method, f"/api/v1/config/versions/{bad}/keep")
                    assert st == 404 and out["error"] == "not_found", (bad, method, st, out)
            st, out, _h = admin.call("PUT", path, {"note": "before the swap"})
            assert st == 200 and out["changed"] and out["kept"]["note"] == "before the swap" \
                and out["kept"]["by"] == "api-token:root" and out["kept_count"] == 1 and \
                out["kept_max"] == C.KEPT_MAX and out["version"] == names[1], out
            st, out, _h = admin.call("PUT", path, {"note": "before the swap"})
            assert st == 200 and not out["changed"], out
            st, out, _h = admin.call("PUT", f"/api/v1/config/versions/{names[2]}/keep")
            assert st == 200 and out["changed"] and out["kept"]["note"] == "", out
            assert "\tapi_config_version_keep\t" + names[1] + ": before the swap\t" \
                   "api-token:root\n" in audit(a), audit(a)[-600:]
            print("REST: PUT .../keep takes an admin token, a note (400 for a bad one), 404 "
                  "for live, default and an unknown id; audited  OK")

            # GET /config/versions: the mark for every token, who and when for operators up
            iso = time.strftime("%Y-%m-%dT", time.gmtime())
            for client, who in ((view, False), (op, True), (admin, True)):
                st, out, _h = client.call("GET", "/api/v1/config/versions")
                by_id = {v["id"]: v for v in out["versions"]}
                assert by_id["live"]["kept"] is None and by_id[names[0]]["kept"] is None
                mark = by_id[names[1]]["kept"]
                if who:
                    assert mark["note"] == "before the swap" and \
                        mark["by"] == "api-token:root" and mark["time"].startswith(iso), mark
                else:
                    assert mark == {"note": "before the swap"}, mark
            print("REST: GET /config/versions shows the mark and note to every token, who "
                  "and when to operator and admin tokens  OK")

            for name in names[3:C.KEPT_MAX + 1]:
                st, out, _h = admin.call("PUT", f"/api/v1/config/versions/{name}/keep", {})
                assert st == 200 and out["changed"], out
            assert len(a.state.store.kept()) == C.KEPT_MAX
            st, out, _h = admin.call("PUT", f"/api/v1/config/versions/{names[0]}/keep")
            assert st == 409 and out["error"] == "kept_limit" and \
                "10 versions are kept already" in out["detail"], out
            st, out, _h = admin.call("DELETE", path)
            assert st == 200 and out["changed"] and out["kept"] is None and \
                out["kept_count"] == C.KEPT_MAX - 1, out
            st, out, _h = admin.call("DELETE", path)
            assert st == 200 and not out["changed"], out
            # kept.json that can't be read: 409, and it stays as it is
            kept_path = os.path.join(a.state.store.backup_dir, C.KEPT_FILE)
            with open(kept_path, "rb") as fh:
                good = fh.read()
            with open(kept_path, "wb") as fh:
                fh.write(good[:-3])
            for method in ("PUT", "DELETE"):
                st, out, _h = admin.call(method, f"/api/v1/config/versions/{names[3]}/keep")
                assert st == 409 and out["error"] == "kept_unreadable" and \
                    "kept.json can’t be read: fix or remove it" in out["detail"], (method, out)
            with open(kept_path, "rb") as fh:
                assert fh.read() == good[:-3]
            with open(kept_path, "wb") as fh:
                fh.write(good)
            assert f"\tapi_config_version_release\t{names[1]}\tapi-token:root\n" in audit(a)
            assert audit(a).count("api_config_version_release") == 1
            assert changes._NOT_CHANGES.search("api_config_version_keep") and \
                changes._NOT_CHANGES.search("config_version_release"), \
                "keeping writes no version: not matched as who made one"
            print(f"REST: at most {C.KEPT_MAX} (409 kept_limit); DELETE .../keep releases, "
                  "audited once  OK")

            spec = openapi_spec(None)
            keep = spec["paths"]["/config/versions/{version}/keep"]
            assert set(keep) == {"put", "delete"} and "403" in keep["put"]["responses"]
            assert "kept" in spec["components"]["schemas"]["ConfigVersion"]["properties"]
            assert "config-keep" in API_FEATURES and "config-keep" in \
                spec["paths"]["/info"]["get"]["description"]
            st, info, _h = view.call("GET", "/api/v1/info")
            assert "config-keep" in info["features"], info
            print("REST: openapi.json describes the calls and the mark; /info has config-keep  OK")
    finally:
        at(None)


def _raw(a: App, method: str, path: str, body: bytes):
    st, h, text = a.call(method, path, raw_body=body, headers={
        "Authorization": f"Bearer {ADMIN_T}", "Content-Type": "application/json"})
    return st, json.loads(text), h


def test_pages() -> None:
    try:
        with App(config()) as a:
            names = _backups(a, 3)
            admin, op, view = Client(a, user="admin"), Client(a, user="op"), Client(a, user="view")
            back = {"a": names[2], "b": "live"}
            # admins only, with the CSRF token
            for client in (op, view):
                st, out, _h = client.call("POST", "/changes/keep", fields={
                    "_csrf": CSRF, "version": names[1], "note": "x"})
                assert st == 403, (st, out)
            st, out, _h = admin.call("POST", "/changes/keep", fields={
                "version": names[1], "note": "x"})
            assert st == 403 and "CSRF" in out, (st, out)
            st, page, _h = admin.call("POST", "/changes/keep", fields={
                "_csrf": CSRF, "version": names[1], "note": "a\nb", **back})
            assert st == 400 and "Not kept: A note is plain text on one line" in page, page[:500]
            st, out, h = admin.call("POST", "/changes/keep", fields={
                "_csrf": CSRF, "version": names[1], "note": "before <b>the</b> swap", **back})
            assert st == 303 and header(h, "location").endswith(
                f"/changes?a={names[2]}&b=live"), (st, h)
            assert f"\tconfig_version_keep\t{names[1]}: before <b>the</b> swap\tadmin\n" in \
                audit(a), audit(a)[-500:]
            st, page, _h = admin.call("GET", f"/changes?a={names[2]}&b=live")
            assert "is kept: neither the limit of 50 versions nor Retention deletes it" in page
            assert page.count('<span class="tag tag-ok">kept</span>') == 1 and \
                "before &lt;b&gt;the&lt;/b&gt; swap" in page and "kept by admin, " in page
            assert page.count("/changes/release") == 1 and page.count("/changes/keep") == 3 \
                and "Keep this version" in page and page.count("Edit note…") == 1 and \
                'value="before &lt;b&gt;the&lt;/b&gt; swap"' in page, \
                "admins: Stop keeping and Edit note… (filled in), Keep… on the others"
            assert "1 version is kept: it is never deleted" in page
            assert "The oldest version still stored." in page and "version kept." not in page
            # Edit note…: the note changes, the version stays kept
            st, out, h = admin.call("POST", "/changes/keep", fields={
                "_csrf": CSRF, "version": names[1], "note": "before the <b>swap</b>",
                "edit": "1", **back})
            assert st == 303 and a.state.store.kept()[names[1]]["note"] == \
                "before the <b>swap</b>", (st, out)
            st, page, _h = admin.call("GET", f"/changes?a={names[2]}&b=live")
            assert "The note of the kept version of" in page and "is saved." in page
            st, out, h = admin.call("POST", "/changes/keep", fields={
                "_csrf": CSRF, "version": names[1], "note": "before <b>the</b> swap",
                "edit": "1"})
            assert st == 303
            st, page, _h = op.call("GET", "/changes")
            assert '<span class="tag tag-ok">kept</span>' in page and "kept by admin, " in page \
                and "&lt;b&gt;the&lt;/b&gt; swap" in page and "/changes/keep" not in page and \
                "/changes/release" not in page
            st, page, _h = view.call("GET", "/changes")
            assert '<span class="tag tag-ok">kept</span>' in page and "kept by" not in page \
                and "&lt;b&gt;the&lt;/b&gt; swap" in page and "/changes/keep" not in page
            st, page, _h = admin.call("GET", "/changes?mapping=a00000000001")
            assert "1 version is kept" in page, "counted over all versions, not those shown"
            print("page: Keep… with a note (admins, CSRF), the mark and note for every role, "
                  "who kept it for operators and admins; audited  OK")

            # Settings -> Configuration backups
            st, page, _h = admin.call("GET", "/settings")
            assert "Versions kept under Change history stay however old they are" in page and \
                "A version kept under Change history (marked kept) stays" in page
            assert page.count('<span class="tag tag-ok">kept</span>') == 1 and \
                "Kept: Change history →" in page and \
                page.count('name="name" value="' + names[1]) == 0, \
                "a kept one: no Delete (and no other form names it)"
            assert "Delete every configuration backup but 1 kept version?" in page
            st, page, _h = admin.call("POST", "/settings/backups/delete", fields={
                "_csrf": CSRF, "name": names[1]})
            assert st == 400 and "is kept: stop keeping it under Change history first" in page
            st, _out, _h = admin.call("POST", "/settings/backups/delete", fields={
                "_csrf": CSRF, "all": "on"})
            assert st == 303 and a.state.store.backup_names() == [names[1]]
            st, page, _h = admin.call("GET", "/settings")
            assert "2 configuration backups deleted. 1 kept version stays: stop keeping it " \
                   "under Change history to delete it." in page, page[:3000]
            assert "\tconfig_backups_delete_all\t2 backups (1 kept stay)\tadmin\n" in audit(a)
            print("settings: the mark; a kept backup is not deleted (refused, and left by "
                  "Delete all); the retention text says kept versions stay  OK")

            # a deleted account taken out of the backups: still kept
            async def drop_op() -> None:
                async with a.state.edit_config():
                    a.state.config.users = [u for u in a.state.config.users
                                            if u.username != "view"]
            run(a, drop_op())
            st, _out, _h = admin.call("POST", "/settings/backups/remove-account", fields={
                "_csrf": CSRF, "username": "view"})
            assert st == 303, st
            assert names[1] in a.state.store.kept()
            with open(os.path.join(a.state.store.backup_dir, names[1]), encoding="utf-8") as fh:
                assert '"view"' not in fh.read()

            # Stop keeping
            st, out, h = admin.call("POST", "/changes/release", fields={
                "_csrf": CSRF, "version": names[1]})
            assert st == 303 and a.state.store.kept() == {}, (st, out)
            st, page, _h = admin.call("GET", "/changes")
            assert "is no longer kept: it goes as any other version does" in page
            assert f"\tconfig_version_release\t{names[1]}\tadmin\n" in audit(a)
            st, page, _h = admin.call("POST", "/changes/release", fields={
                "_csrf": CSRF, "version": "config-20000101T000000Z.json"})
            assert st == 400 and "No such version" in page
            tr = Client(a, user="admin", lang="tr")
            st, page, _h = tr.call("GET", "/changes")
            assert "Bu sürümü koru" in page and "Koru…" in page and \
                "Hâlâ saklanan en eski sürüm." in page, page[-3000:]
            print("page: Edit note…; a deleted account removed from the backups keeps the "
                  "mark; Stop keeping; Turkish  OK")

            # a name only kept.json still holds (the backups with the account deleted since):
            # offered, and taken out of who kept it (audited)
            async def bob(add: bool) -> None:
                async with a.state.edit_config():
                    if add:
                        a.state.config.users.append(C.User(
                            username="bob", password_hash=hash_password(PW), role="admin",
                            pwd_version=1))
                    else:
                        a.state.config.users = [u for u in a.state.config.users
                                                if u.username != "bob"]
            run(a, bob(True))
            st, _out, _h = Client(a, user="bob").call("POST", "/changes/keep", fields={
                "_csrf": CSRF, "version": names[1], "note": "bob's"})
            assert st == 303 and a.state.store.kept()[names[1]]["by"] == "bob"
            run(a, bob(False))
            for name in a.state.store.backup_names():
                # (read, closed, then deleted: Windows refuses to delete an open file)
                with open(os.path.join(a.state.store.backup_dir, name), encoding="utf-8") as fh:
                    holds = '"bob"' in fh.read()
                if holds:
                    a.state.store.delete_backup(name)
            st, page, _h = admin.call("GET", "/settings")
            assert '<option value="bob">bob</option>' in page, "offered: kept.json names it"
            st, _out, _h = admin.call("POST", "/settings/backups/remove-account", fields={
                "_csrf": CSRF, "username": "bob"})
            assert st == 303, st
            st, page, _h = admin.call("GET", "/settings")
            assert "'bob' no longer shows as who kept 1 version." in html.unescape(page) and \
                '<option value="bob">' not in page
            assert a.state.store.kept()[names[1]]["by"] == "" and \
                a.state.store.kept()[names[1]]["note"] == "bob's"
            assert "\tconfig_backup_account_remove\tbob: 0 backups, 1 kept versions\tadmin\n" \
                in audit(a), audit(a)[-400:]
            print("settings: a name only kept.json holds is offered and taken out of who kept "
                  "the version (audited)  OK")

            # a kept.json that can't be read: admins are told on both pages; Keep refused
            path = os.path.join(a.state.store.backup_dir, C.KEPT_FILE)
            with open(path, "rb") as fh:
                good = fh.read()
            with open(path, "wb") as fh:
                fh.write(good[:len(good) // 2])
            told = "backups/kept.json can’t be read: fix or remove it; until then no " \
                   "configuration backup is pruned."
            for client, url, shown in ((admin, "/changes", True), (admin, "/settings", True),
                                       (op, "/changes", False)):
                st, page, _h = client.call("GET", url)
                assert st == 200 and (told.replace("/", os.sep, 1) in page) == shown, \
                    (url, shown)
            st, page, _h = admin.call("POST", "/changes/keep", fields={
                "_csrf": CSRF, "version": names[1], "note": "x"})
            assert st == 400 and told.replace("/", os.sep, 1) in page
            st, page, _h = admin.call("POST", "/settings/backups/delete", fields={
                "_csrf": CSRF, "all": "on"})
            assert st == 400 and told.replace("/", os.sep, 1) in page
            with open(path, "rb") as fh:
                assert fh.read() == good[:len(good) // 2], "left as it is"
            with open(path, "wb") as fh:
                fh.write(good)
            print("pages: a kept.json that can't be read is told to admins (Change history, "
                  "Settings); Keep and Delete all refused, the file left as it is  OK")
    finally:
        at(None)


def test_store_odd_notes() -> None:
    """A log set after a start-up save still gets the warning; times out of range; who kept
    a version that is no account."""
    d, store = _store()
    try:
        cfg = AppConfig()
        _saves(store, cfg, 1, 4)
        path = os.path.join(store.backup_dir, C.KEPT_FILE)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{")
        quiet = ConfigStore(store.path)   # (a new start: no log set yet)
        cfg = quiet.load()
        cfg.trace_max_age_days = 50
        quiet.save(cfg)                   # (the start-up save: before AppState sets the log)
        mine: list[str] = []
        quiet.log = mine.append
        cfg.trace_max_age_days = 51
        quiet.save(cfg)
        assert len([m for m in mine if "kept.json can't be read" in m]) == 1, mine
        print("store: an unreadable kept.json is logged once the log is set, also after a "
              "start-up save  OK")

        names = store.backup_names()
        with open(path, "w", encoding="utf-8") as fh:   # (json reads Infinity as inf)
            fh.write(f'{{"{names[0]}": {{"note": "a", "time": 1e20}}, '
                     f'"{names[1]}": {{"note": "b", "time": Infinity}}, '
                     f'"{names[2]}": {{"note": "c", "time": "soon"}}}}')
        assert len(store.kept()) == 3 and \
            all(e["time"] is None for e in store.kept().values()), store.kept()
        for value in (1e20, float("inf"), -1, "x", True, None):
            assert C.epoch_or_none(value) is None, value
        assert C.epoch_or_none(T0) == T0
        assert kept.view({"note": "", "by": "", "time": float("inf")}, "admin")["time"] is None
        with open(os.path.join(store.backup_dir, C.AUTHORS_FILE), "w", encoding="utf-8") as fh:
            json.dump({names[0]: {"user": "ann", "via": "web", "time": 1e20}}, fh)
        assert store.authors()[names[0]]["time"] is None
        assert changes.author_view({"user": "a", "time": 1e300}, "admin")["time"] is None
        print("store: a time out of range in kept.json or authors.json reads as unknown  OK")

        with open(path, "w", encoding="utf-8") as fh:
            json.dump({n: {"note": "", "by": by, "time": T0} for n, by in zip(names, (
                "(no login)", "cluster-peer:n1/api-token:ci", "carol (token:x)"))}, fh)
        assert store.keepers() == {"carol"}, store.keepers()
        print("store: who kept a version is offered for removal only when it is an account's "
              "name  OK")
    finally:
        at(None)
        shutil.rmtree(d, ignore_errors=True)


def test_rereview_pages() -> None:
    """The page and REST answers around a released, unreadable or odd kept.json; an account
    removal whose kept.json part fails; a backup nested too deep."""
    try:
        with App(config()) as a:
            names = _backups(a, 3)
            admin, adm = Client(a, user="admin"), Client(a, ADMIN_T)
            store = a.state.store
            # Edit note… of a version released meanwhile: refused, not kept again
            store.keep(names[1], "first", "admin")
            store.release(names[1])
            st, page, _h = admin.call("POST", "/changes/keep", fields={
                "_csrf": CSRF, "version": names[1], "note": "edited", "edit": "1"})
            assert st == 400 and "is no longer kept: Keep… keeps it again." in page
            assert store.kept() == {}
            print("page: Edit note… of a version no longer kept is refused  OK")

            # REST: kept_unreadable; a time out of range is no 500
            st, out, _h = adm.call("GET", "/api/v1/config/versions")
            assert st == 200 and out["kept_unreadable"] is False
            path = os.path.join(store.backup_dir, C.KEPT_FILE)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{")
            st, out, _h = adm.call("GET", "/api/v1/config/versions")
            assert st == 200 and out["kept_unreadable"] is True and \
                all(v["kept"] is None for v in out["versions"]), out
            schema = openapi_spec(None)["components"]["schemas"]["ConfigVersions"]
            assert "kept_unreadable" in schema["properties"]
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({names[0]: {"note": "n", "by": "x", "time": 1e20}}, fh)
            with open(os.path.join(store.backup_dir, C.AUTHORS_FILE), "w",
                      encoding="utf-8") as fh:
                json.dump({names[0]: {"user": "x", "via": "web", "time": 1e20}}, fh)
            st, out, _h = adm.call("GET", "/api/v1/config/versions")
            assert st == 200 and out["versions"][2]["kept"] == {
                "note": "n", "by": "x", "time": None} and \
                out["versions"][2]["author"]["time"] is None, out["versions"][2]
            st, page, _h = admin.call("GET", "/changes")
            assert st == 200 and "kept by x, — UTC" in page
            os.remove(path)
            print("REST: kept_unreadable says kept.json can't be read; a time out of range "
                  "is shown as unknown, no 500  OK")

            # an account removal whose kept.json part fails: the backups part is done,
            # logged, audited and said; the rest is told
            async def bob(add: bool) -> None:
                async with a.state.edit_config():
                    if add:
                        a.state.config.users.append(C.User(
                            username="bob", password_hash=hash_password(PW), role="admin",
                            pwd_version=1))
                    else:
                        a.state.config.users = [u for u in a.state.config.users
                                                if u.username != "bob"]
            run(a, bob(True))
            store.keep(names[1], "bob's", "bob")
            run(a, bob(False))
            real = C._replace_file

            def failing(directory: str, target: str, text: str) -> None:
                if target.endswith(C.KEPT_FILE):
                    raise PermissionError(13, "in use", target)
                real(directory, target, text)
            C._replace_file = failing
            try:
                st, _out, _h = admin.call("POST", "/settings/backups/remove-account", fields={
                    "_csrf": CSRF, "username": "bob"})
                assert st == 303, st
                st, page, _h = admin.call("GET", "/settings")
                text = html.unescape(page)
                assert "'bob' was removed from 1 configuration backup." in text and \
                    "Who kept a version could not be changed: [Errno 13] in use" in text, \
                    text[:2000]
                assert "\tconfig_backup_account_remove\tbob: 1 backups; kept.json not " \
                       "changed: [Errno 13] in use" in audit(a), audit(a)[-500:]
                assert any("kept.json not changed" in m for m in a.lines)
                # only kept.json holds the name now, and its write fails: refused, told
                st, page, _h = admin.call("POST", "/settings/backups/remove-account", fields={
                    "_csrf": CSRF, "username": "bob"})
                assert st == 400 and "Who kept a version could not be changed" in page
            finally:
                C._replace_file = real
            assert store.kept()[names[1]]["by"] == "bob"
            # "(no login)" is nobody's account: not taken out of anything
            store.keep(names[2], "", "(no login)")
            st, page, _h = admin.call("GET", "/settings")
            assert '<option value="(no login)">' not in page
            st, page, _h = admin.call("POST", "/settings/backups/remove-account", fields={
                "_csrf": CSRF, "username": "(no login)"})
            assert st == 400 and "is no account name" in html.unescape(page)
            assert store.kept()[names[2]]["by"] == "(no login)"
            print("settings: an account removal whose kept.json part fails is done for the "
                  "backups, logged, audited and told; '(no login)' is no account  OK")

            # a backup nested too deep: the restore preview and the restore say it can't be
            # read (no 500)
            deep = "config-20200101T000000Z.json"
            with open(os.path.join(store.backup_dir, deep), "w", encoding="utf-8") as fh:
                fh.write("[" * 100000 + "]" * 100000)
            st, page, _h = admin.call("GET", f"/settings?restore={deep}")
            assert st == 200 and "Could not read the backup" in page
            st, page, _h = admin.call("POST", "/settings/backups/restore", fields={
                "_csrf": CSRF, "name": deep})
            assert st == 400 and "Could not read the backup" in page
            st, page, _h = admin.call("GET", "/settings")
            assert st == 200
            print("settings: a backup nested too deep can't be restored, said so (no 500)  OK")
    finally:
        at(None)


# ------------------------------------------------------------------ kept before 3.8.0
def _version_37(a: App, t0: float) -> tuple[str, str, str]:
    """The fixture's 3.7.2 version, its upgrade's start-up save F (Telnet console's
    bootloader had been used then) and a change after it: RFC's bootloader used and set up
    only after the upgrade; Telnet console's traces gone since. (v37, F, that change)"""
    from tests.config import test_change_history_bootloader as boot
    from ser2netweb.bootenv import board as boardmod
    v37, upgrade = boot._upgrade_app(a, {boot.TELNET}, t0)
    a.state.store.keep(v37, "before the 3.8 upgrade", "admin")
    shutil.rmtree(os.path.join(a.state.data_dir, "bootenv", boot.TELNET))
    boot._write(os.path.join(a.state.data_dir, "bootenv", boot.RFC),
                f"{int((t0 - 1800) * 1000)}-0123456789ab.json", {"id": "0123456789ab"})

    async def set_board() -> None:
        async with a.state.edit_config():
            a.state.config.bootenv["boards"][boot.RFC] = boardmod.parse_board(
                {"type": "uboot", "options": {"prompt": "rfc> "}})
    at(t0 - 1800)
    run(a, set_board())
    at(None)
    return v37, upgrade, a.state.store.backup_names()[0]


def _read_37(a: App, v37: str) -> dict:
    """How the 3.7 version reads (as a difference and a restore read it), nothing cached."""
    changes._SUMMARIES.clear()
    changes._PARSED.clear()
    changes._FACTS.clear()
    return {"load": changes._load(a.state, v37)}


def _check_37(a: App, v37: str, before: dict, how: str) -> None:
    """After F is gone: the 3.7 version reads as while F was there; the listing's pair
    after it and an admin's restore from it too."""
    from tests.config import test_change_history_bootloader as boot
    names = a.state.store.backup_names()
    assert v37 in names and v37 in a.state.store.kept(), (how, names)
    assert _read_37(a, v37) == before, f"{how}: the 3.7 version reads otherwise without F"
    vs = {v.id: v for v in run(a, changes.versions(a.state, "admin"))}
    i = names.index(v37)
    if i:   # (the backup after it: what changed into it, in the summaries' own process)
        nxt = names[i - 1]
        want = changes.Summary.of(changes.diff(before["load"], changes._load(a.state, nxt)))
        got = vs[nxt].changes
        assert got is not None and got.to_json("admin") == want.to_json("admin") and \
            [m["id"] for m in got.to_json("admin")["mappings"]] == [boot.RFC] and \
            got.bootloader_only == [boot.RFC], (how, got, want)
    out = run(a, changes.restore(a.state, v37, changes.MAPPING, boot.TELNET, role="admin"))
    assert out.bootloader is not None and out.bootloader.status == "same" and \
        a.state.bootenv.board_kind(boot.TELNET) == "uboot", (how, out.bootloader)
    out = run(a, changes.restore(a.state, v37, changes.MAPPING, boot.RFC, role="admin"))
    assert out.bootloader is not None and out.bootloader.status == "restored" and \
        a.state.bootenv.board_kind(boot.RFC) == "none", (how, out.bootloader)


def test_kept_before_3_8() -> None:
    """A kept 3.7 version outlives its upgrade's save F (pruned by count, by age, by Delete
    all): what F said is noted with its mark, so it reads, lists and restores the same."""
    from tests.config import test_change_history_bootloader as boot
    kept_max = C.BACKUPS_KEPT
    try:
        # by count
        with App(boot._fixture()) as a:
            t0 = time.time() - 7200
            v37, upgrade, _change = _version_37(a, t0)
            noted = a.state.store.kept()[v37]["upgrade_used"]
            assert noted == [boot.TELNET], noted
            before = _read_37(a, v37)
            C.BACKUPS_KEPT = 2
            for i in range(3):
                at(t0 - 1000 + i * 100)
                a.state.config.trace_max_age_days = i + 1
                run(a, a.state.write_config())
            at(None)
            assert upgrade not in a.state.store.backup_names()
            _check_37(a, v37, before, "pruned by count")
            C.BACKUPS_KEPT = kept_max
            # its note edited: what was noted stays; stopping keeping drops it
            a.state.store.keep(v37, "edited", "admin", edit=True)
            assert a.state.store.kept()[v37]["upgrade_used"] == noted
            assert a.state.store.release(v37) and C.KEPT_FILE not in os.listdir(
                a.state.store.backup_dir)
        # by age (the hourly retention)
        with App(boot._fixture()) as a:
            t0 = time.time() - 10 * 86400
            v37, upgrade, _change = _version_37(a, t0)
            before = _read_37(a, v37)
            for i in range(C.BACKUPS_MIN_KEPT + 1):
                at(time.time() - 600 + i * 60)
                a.state.config.trace_max_age_days = i + 1
                run(a, a.state.write_config())
            at(None)
            a.state.config.log_max_age_days = 2
            run(a, a.state.run_retention())
            assert upgrade not in a.state.store.backup_names()
            _check_37(a, v37, before, "pruned by age")
        # by Delete all (the kept one stays alone)
        with App(boot._fixture()) as a:
            v37, upgrade, _change = _version_37(a, time.time() - 7200)
            before = _read_37(a, v37)
            a.state.store.delete_backups()
            assert a.state.store.backup_names() == [v37]
            _check_37(a, v37, before, "Delete all")
        print("kept 3.7 version: what its upgrade's save said is noted with the mark; with "
              "that save pruned (by count, by age, by Delete all) it reads, lists and "
              "restores the same (U-Boot where the traces went, none where the bootloader "
              "was used only after)  OK")

        # keeping it while F can't be read: refused, nothing noted; a hand-edited
        # upgrade_used of another shape is ignored
        from tests.config.test_change_history import token
        with App(dict(boot._fixture(), api_tokens=[
                token("00000000000000e3", "root", ADMIN_T, "admin")])) as a:
            v37, upgrade = boot._upgrade_app(a, {boot.TELNET}, time.time() - 7200)
            changes._FACTS.clear()
            real = changes._read_uboot

            def failing(path: str):
                raise OSError("in use (test)")
            changes._read_uboot = failing
            try:
                try:
                    a.state.store.keep(v37, "", "admin")
                    raise AssertionError("kept with its upgrade's save unread")
                except C.KeepNotNow as e:
                    assert f"{upgrade} can’t be read now" in str(e) and "try again" in str(e)
                st, out, _h = Client(a, ADMIN_T).call(
                    "PUT", f"/api/v1/config/versions/{v37}/keep", {"note": "x"})
                assert st == 409 and out["error"] == "unreadable", (st, out)
            finally:
                changes._read_uboot = real
            assert a.state.store.kept() == {}
            for odd in ("TELNET", [1, 2], {"a": 1}, None):
                with open(os.path.join(a.state.store.backup_dir, C.KEPT_FILE), "w",
                          encoding="utf-8") as fh:
                    json.dump({v37: {"note": "", "upgrade_used": odd}}, fh)
                assert "upgrade_used" not in a.state.store.kept()[v37]
                changes._PARSED.clear()
                assert changes._upgrade_of(a.state, v37) == (True, frozenset({boot.TELNET}))
                st, out, _h = Client(a, ADMIN_T).call("GET", "/api/v1/config/versions")
                assert st == 200, (odd, st)
        print("kept 3.7 version: refused while its upgrade's save can't be read (try again); "
              "an upgrade_used of another shape is ignored  OK")
    finally:
        C.BACKUPS_KEPT = kept_max
        at(None)


def main() -> None:
    test_store()
    test_store_rewrites()
    test_store_unreadable()
    test_listing_failure()
    test_keep_races_pruning()
    test_store_odd_notes()
    test_downgrade()
    test_retention()
    test_rest()
    test_pages()
    test_rereview_pages()
    test_kept_before_3_8()
    assert kept.KEEP_ACTION == "config_version_keep"
    print("\nPASS: keep a version: never pruned, at most 10, REST, page, Settings, downgrade")


if __name__ == "__main__":
    main()
