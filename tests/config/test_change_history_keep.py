"""Keep a version of the configuration (3.9.0: ser2netweb/kept.py, ConfigStore.keep).

  * the store: a kept backup is never pruned, by the newest BACKUPS_KEPT (and it doesn't
    count toward them: 50 others stay) nor by age (nor counted among the newest
    BACKUPS_MIN_KEPT); at most KEPT_MAX (the 11th refused, a kept one's note changed at the
    limit); the note (at most 200 characters, one line of plain text, may be empty);
    deleting a kept backup is refused until it is released, deleting all leaves the kept
    ones (and who wrote them); taking a deleted account out of every backup keeps the
    mark (and takes the account out of who kept it); identical content is not written
    again (the mark stays), a start or stop after keeping the newest backup writes a
    backup of its own instead of replacing the kept one; entries of backups that are gone
    are dropped; a kept.json that can't be read stops pruning (logged) rather than lose a
    kept backup;
  * a downgrade: v3.8.0's own ConfigStore (`git archive v3.8.0`, in a child process)
    saves next to kept.json without a complaint, leaves the file as it is and prunes the
    kept backup as any other (the guide's downgrade note); the store here then drops its
    entry;
  * the REST API (feature config-keep, openapi.json): PUT / DELETE
    /config/versions/{version}/keep take an admin token (403 operator and viewer), 400 for
    a bad body or note, 404 for an id that is no backup, 409 kept_limit; audited
    (api_config_version_keep / api_config_version_release); GET /config/versions shows
    the mark and note to every token, who and when to operator and admin tokens;
  * the page (/changes): the mark and the note for every role, who kept it for operators
    and admins, Keep… / Stop keeping for admins only (Post/Redirect/Get, CSRF, audited
    config_version_keep / config_version_release); Settings -> Configuration backups: the
    mark, no Delete for a kept one (a POST is refused), Delete all leaves it, the retention
    text; a deleted account removed from the backups keeps the mark; Turkish texts.
No sockets: the app runs in this process (tests/_asgi.py); the mappings stay disabled.

Run: python3 tests/config/test_change_history_keep.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header
from tests.config.test_change_history import (
    ADMIN_T, CSRF, OP_T, VIEW_T, Client, at, audit, config, run,
)

from ser2netweb import changes, kept
from ser2netweb import config as C
from ser2netweb.config import AppConfig, ConfigStore
from ser2netweb.web.api import API_FEATURES, openapi_spec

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
                    "\ud800", 5, None):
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
        print("store: a note is one line of plain text of at most 200 characters; only "
              "backups are kept  OK")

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
        # it (Bob's token) goes from the mark, the note stays
        assert store.remove_account("Bob") == 3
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

        # kept.json can't be read (a folder in its place, as a stand-in for a read that
        # fails): nothing is pruned, and nothing deleted
        path = os.path.join(store.backup_dir, C.KEPT_FILE)
        os.remove(path)
        os.makedirs(path)
        logged.clear()
        names = store.backup_names()
        assert store.prune_backups(1.0, T0 + 10 ** 8) == [] and store.backup_names() == names
        assert any("can't be read: no configuration backup is pruned" in m for m in logged), \
            logged
        for call in (store.delete_backups, lambda: store.delete_backup(names[-1]),
                     lambda: store.keep(names[-1], "", "ann")):
            try:
                call()
                raise AssertionError("went ahead without kept.json")
            except OSError:
                pass
        assert store.backup_names() == names
        os.rmdir(path)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("[1, 2]")   # (not ser2netweb's: as none)
        assert store.kept() == {} and store.keep(newest, "", "ann")[1]
        print("store: entries of backups that are gone are dropped; a kept.json that can't "
              "be read stops pruning and deleting (logged)  OK")
    finally:
        at(None)
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ back to 3.8.0
TAG = "v3.8.0"
CHILD = r"""
import json, os, sys, time
root, data, first = sys.argv[1:4]
sys.path.insert(0, root)
import ser2netweb
assert ser2netweb.__version__ == "3.8.0", ser2netweb.__version__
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
    from tests.config.test_upgrade_from_3_7 import _git, child_env, unpack
    if _git("cat-file", "-e", f"{TAG}:ser2netweb").returncode != 0:
        shallow = _git("rev-parse", "--is-shallow-repository").stdout.strip() == "true"
        _git("fetch", *(["--depth=1"] if shallow else []), "origin", "tag", TAG, timeout=60)
    if _git("cat-file", "-e", f"{TAG}:ser2netweb").returncode != 0:
        assert not os.environ.get("CI"), f"CI: the tag {TAG} could not be had"
        print(f"downgrade: skipped (no {TAG} tag here, and it could not be fetched)")
        return
    tmp = tempfile.mkdtemp(prefix="s2n_keep38_")
    try:
        code = os.path.join(tmp, "code")
        os.makedirs(code)
        unpack(subprocess.run(["git", "archive", TAG, "ser2netweb"], cwd=_root(), check=True,
                              capture_output=True).stdout, code)
        data = os.path.join(tmp, "data")
        store = ConfigStore(os.path.join(data, "config.json"))
        cfg = AppConfig()
        _saves(store, cfg, 1, 1 + C.BACKUPS_KEPT)   # (as many as 3.8.0 keeps)
        oldest = store.backup_names()[-1]
        store.keep(oldest, "kept in 3.9", "ann")
        before = _kept_file(store)
        res = subprocess.run([sys.executable, "-c", CHILD, code, data, "1000"], cwd=tmp,
                             capture_output=True, text=True, encoding="utf-8", timeout=120,
                             env=child_env())
        assert res.returncode == 0, f"the 3.8.0 child failed: {res.stderr[-1500:]}"
        names = json.loads(res.stdout.strip().splitlines()[-1])["names"]
        assert len(names) == C.BACKUPS_KEPT and oldest not in names, \
            "3.8.0 prunes as before: the kept backup goes too (the guide says so)"
        assert _kept_file(store) == before, "3.8.0 leaves kept.json as it is"
        store2 = ConfigStore(os.path.join(data, "config.json"))
        assert store2.kept() == {} and store2.load().trace_max_age_days == 1002
        store2.keep(names[0], "", "ann")
        assert set(_kept_file(store2)) == {names[0]}, "the entry of the pruned one is dropped"
        print("downgrade: 3.8.0's store saves next to kept.json, leaves it as it is and prunes "
              "the kept backup as any other; back here its entry is dropped  OK")
    finally:
        at(None)
        shutil.rmtree(tmp, ignore_errors=True)


def _root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ------------------------------------------------------------------ REST and pages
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
                                      ({"note": "a\nb"}, 400, "validation")):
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
            assert page.count("/changes/release") == 1 and page.count("/changes/keep") == 2 \
                and "Keep this version" in page, "admins: Stop keeping, Keep… on the others"
            assert "1 version is kept: it is never deleted" in page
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
            assert "Bu sürümü koru" in page and "Koru…" in page, page[-3000:]
            print("page: a deleted account removed from the backups keeps the mark; Stop "
                  "keeping; Turkish  OK")
    finally:
        at(None)


def main() -> None:
    test_store()
    test_store_rewrites()
    test_downgrade()
    test_rest()
    test_pages()
    assert kept.KEEP_ACTION == "config_version_keep"
    print("\nPASS: keep a version: never pruned, at most 10, REST, page, Settings, downgrade")


if __name__ == "__main__":
    main()
