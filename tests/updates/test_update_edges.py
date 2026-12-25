"""The edges of the update modules (ser2netweb/updates/stage.py, check.py, policy.py,
guards.py, selfcheck.py, howto.py and the texts of web/routes/updates.py) that the flows of
the other update tests don't reach: files and answers that are not what they should be, a
state that can't tell, the texts of every refusal. A stand-in for GitHub on 127.0.0.1
(tests/_fake_github.py) and temporary folders: the real GitHub is never asked, nothing is
installed.

  * staging: a staged file replaced by a folder is not the one verified; a file of the
    staged folder that can't be written ends the staging ("io", no temporary file left,
    no staged.json); a folder's file shorter than its manifest says is not kept (no .part
    left); a disk whose free space can't be read does not stop it; a GitHub release whose
    manifest attestation could not be asked during the staging's own check is asked once
    more, and staged as available with both attestations; a `peer` source without the
    cluster and a source of an unknown kind have no file to take;
  * the check: a state file with an ETag and a manifest but no tag (GitHub's 304 then
    names no release: said, the ETag dropped, the next check works); a release whose
    manifest is of another version (refused, the manifest not kept); a folder's manifest
    over its size limit; GitHub's manifest of a folder's release that can't be read
    (unverified, "unreadable");
  * the window and the ring (policy.py): a start or a length that can't be used reads as
    the default; local times that never come put the next window a week later; a time
    that can't be shown is "?"; a node's list of failed versions given as plain versions;
    an early-ring node that runs a newer version than the one waited for, whose own
    installation of it failed; root's updater trusts a folder written another way;
  * a state that can't tell (guards.py, selfcheck.py): live changes, bootloader jobs, the
    power-on requests of two-step resets and the clients that can't be read stop no
    update; an open power-on request is listed; what runs is noted without its live
    changes when those can't be read;
  * howto: a kind of installation it does not know has no steps, only the guide;
  * the pages: why an install or an approval was refused, in English and Turkish (updates
    off, nothing offered, busy, not installable, not in the mode auto, no approval
    needed), each through Settings -> Updates' forms for an admin (an operator gets 403);
    why a release waits for an approval, for each reason; a body limit's error passes
    through the REST API's JSON reading.

Run: python3 tests/updates/test_update_edges.py
"""
import asyncio
import calendar
import contextlib
import hashlib
import os
import shutil
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._fake_github import FakeGitHub, release_files

from ser2netweb import __version__, i18n, layout
from ser2netweb.config import UpdateSettings, UpdateSource
from ser2netweb.state import LOG_STDOUT_ENV
from ser2netweb.updates import MANIFEST, SUMS, guards, howto, install, policy, selfcheck, stage
from ser2netweb.updates.check import Cache, run_check
from ser2netweb.updates.manifest import MANIFEST_MAX_BYTES, Asset
from ser2netweb.updates.service import InstallRefused
from ser2netweb.updates.version import parse as parse_v
from ser2netweb.web import auth
from ser2netweb.web.routes import updates as updates_view

os.environ.setdefault(LOG_STDOUT_ENV, "off")
V = parse_v(__version__)
PATCH = f"{V.major}.{V.minor}.{V.patch + 1}"
PATCH2 = f"{V.major}.{V.minor}.{V.patch + 2}"
MINOR = f"{V.major}.{V.minor + 1}.0"
PW = "update-edges-pass-1"
CSRF = "update-edges-csrf"
TOKEN = "s2n_admin_token_for_the_update_edges"

# These tests' installation is a pip environment, whatever runs them: the file a release
# has for it is the wheel. (A kind that is given stays as given.)
_install_kind = howto.install_kind
howto.install_kind = lambda kind=None, root="/": (
    layout.PIP if kind is None else _install_kind(kind, root))


def wheel(version: str) -> str:
    return f"ser2netweb-{version}-py3-none-any.whl"


class FlakyGitHub(FakeGitHub):
    """The GitHub stand-in, whose attestations answer 503 the next `attest_failures`
    times they are asked."""

    def __init__(self) -> None:
        super().__init__()
        self.attest_failures = 0

    def answer(self, h):
        if "/attestations/" in h.path and self.attest_failures > 0:
            self.attest_failures -= 1
            return self._send(h, 503, b"busy")
        return super().answer(h)


def refused(code: str, call, *words: str) -> stage.StageError:
    try:
        call()
    except stage.StageError as e:
        assert e.code == code, (e.code, str(e))
        for word in words:
            assert word in str(e), (word, str(e))
        return e
    raise AssertionError(f"staged, expected {code}")


def mirror(tmp: str, version: str, name: str = "mirror") -> str:
    folder = os.path.join(tmp, name)
    os.makedirs(folder)
    files, manifest, sums = release_files(version)
    for fname, data in {**files, MANIFEST: manifest, SUMS: sums}.items():
        with open(os.path.join(folder, fname), "wb") as fh:
            fh.write(data)
    return folder


def problems(result: dict) -> list[str]:
    return [p["code"] for p in result.get("problems") or []]


# ---------------------------------------------------------------------------- staging
def test_staged_files():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)
        data_dir = os.path.join(tmp, "data")
        staged, _result = stage.stage(data_dir, UpdateSettings(), __version__, "wheel", Cache(),
                                      api=gh.url, site=gh.url)
        path = stage.staged_file(data_dir, staged)
        stage.verify_staged(data_dir, staged)
        # the staged file is a folder now: not the one verified (no regular file)
        os.remove(path)
        os.makedirs(os.path.join(path, "inside"))
        refused("io", lambda: stage.verify_staged(data_dir, staged), "is not the one",
                wheel(PATCH))
        assert stage.read_staged(data_dir) is None, "a folder in its place is no staged file"
        shutil.rmtree(path)
        # a device is no file to hash: refused at once, not read (/dev/zero never ends)
        if os.name == "posix":
            try:
                stage._sha256_of("/dev/zero")
            except OSError as e:
                assert str(e) == "zero is not a regular file", e
            else:
                raise AssertionError("/dev/zero was hashed")
        # a file of the staged folder can't be written: nothing is kept, no temporary file
        folder = install.staged_dir(data_dir, PATCH)
        blocker = os.path.join(folder, MANIFEST)
        os.remove(blocker)
        os.makedirs(os.path.join(blocker, "x"))
        os.remove(os.path.join(folder, install.STAGED_FILE))
        refused("io", lambda: stage.stage(data_dir, UpdateSettings(), __version__, "wheel",
                                          Cache(), api=gh.url, site=gh.url),
                "could not be kept in the data folder")
        assert not [n for n in os.listdir(folder) if n.endswith(".tmp")], os.listdir(folder)
        assert not os.path.exists(os.path.join(folder, install.STAGED_FILE))
        assert stage.read_staged(data_dir) is None
        shutil.rmtree(blocker)
        # the disk's free space can't be read: the staging goes on all the same (the file
        # is fetched again)
        os.remove(path)
        kept = shutil.disk_usage

        def unreadable(_path):
            raise OSError(5, "Input/output error")
        shutil.disk_usage = unreadable
        try:
            staged, _result = stage.stage(data_dir, UpdateSettings(), __version__, "wheel",
                                          Cache(), api=gh.url, site=gh.url)
        finally:
            shutil.disk_usage = kept
        assert staged["version"] == PATCH and stage.read_staged(data_dir)["version"] == PATCH
        stage.verify_staged(data_dir, staged)
        assert sum(p.endswith(f"/{wheel(PATCH)}") for _m, p, _h in gh.requests
                   if p.startswith("/files/")) == 3, "fetched each time it was not there"
    print("staging: a staged file that became a folder is not the one verified, a device is "
          "not read; a file that can't be written ends it (no temporary file, no "
          "staged.json); free space that can't be read stops nothing  OK")


def test_folder_file_short():
    with tempfile.TemporaryDirectory() as tmp:
        folder = mirror(tmp, MINOR)
        with open(os.path.join(folder, wheel(MINOR)), "r+b") as fh:
            fh.truncate(1000)                          # shorter than the manifest says
        data_dir = os.path.join(tmp, "data")
        settings = UpdateSettings(sources=[UpdateSource("folder", path=folder)],
                                  require_github_match=False)
        r = run_check(settings, __version__, "wheel", Cache())
        assert r["state"] == "available" and "asset-missing" in problems(r), r
        e = refused("io", lambda: stage.stage(data_dir, settings, __version__, "wheel", Cache()),
                    "could not be copied", "1000 bytes, the manifest says 2048")
        assert e.result is not None and e.result["state"] == "available"
        target = install.staged_dir(data_dir, MINOR)
        assert not [n for n in os.listdir(target) if n.endswith(".part")], os.listdir(target)
        assert not os.path.exists(os.path.join(target, wheel(MINOR)))
        assert stage.read_staged(data_dir) is None
    print("a folder's file shorter than its manifest says is not kept (no .part)  OK")


def test_attestation_asked_again():
    with tempfile.TemporaryDirectory() as tmp, FlakyGitHub() as gh:
        every = gh.publish(PATCH)
        manifest_sha = hashlib.sha256(every[MANIFEST]).hexdigest()
        gh.attest_failures = 1     # the staging's own check can't ask it; right after, it can
        cache = Cache()
        staged, result = stage.stage(tmp, UpdateSettings(), __version__, "wheel", cache,
                                     api=gh.url, site=gh.url)
        assert result["state"] == "available" and \
            result["verification"]["attestation"] == "unknown", result
        assert staged["state"] == "available" and staged["verification"] == {
            "sums": "ok", "attestation": "ok", "file_attestation": "ok"}, staged
        asked = [p for _m, p, _h in gh.requests if p.endswith(f"sha256:{manifest_sha}")]
        assert len(asked) == 2, asked
        assert cache.attested.get(manifest_sha) == "ok"
    print("GitHub: a manifest attestation the check could not ask is asked again by the "
          "staging: staged available with both attestations  OK")


def test_fetch_kinds():
    with tempfile.TemporaryDirectory() as tmp:
        asset = Asset("wheel", wheel(PATCH), "0" * 64, 10)
        dest = os.path.join(tmp, wheel(PATCH))
        e = refused("io", lambda: stage._fetch(UpdateSource("peer", node="plant-2"), f"v{PATCH}",
                                               asset, dest, None, None, peers=None),
                    "plant-2", "running ser2netweb only")
        assert e.result is None
        refused("io", lambda: stage._fetch(types.SimpleNamespace(kind="ftp"), f"v{PATCH}", asset,
                                           dest, None, None), "the kind ftp has no file")
        assert not os.path.exists(dest)
    print("a `peer` source without the cluster, a source of an unknown kind: no file to take  OK")


# ---------------------------------------------------------------------------- the check
def test_check_answers():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)
        cache = Cache()
        r = run_check(UpdateSettings(), __version__, "wheel", cache, api=gh.url, site=gh.url)
        assert r["state"] == "available" and cache.etag and cache.tag == f"v{MINOR}", r
        # a state file with the ETag and the manifest, but no tag: GitHub's 304 names no
        # release; the ETag goes, so the next check asks without it
        odd = Cache(etag=cache.etag, tag="", manifest=cache.manifest, sums=cache.sums)
        n = len(gh.requests)
        r = run_check(UpdateSettings(), __version__, "wheel", odd, api=gh.url, site=gh.url)
        assert gh.requests[n][2].get("If-None-Match") == cache.etag, gh.requests[n:]
        assert r["state"] == "failed" and r["sources"][0]["error"] == \
            "GitHub's answer names no release", r
        assert odd.etag == ""
        r = run_check(UpdateSettings(), __version__, "wheel", odd, api=gh.url, site=gh.url)
        assert r["state"] == "available" and r["latest"]["version"] == MINOR, r
        # a release whose manifest is of another version: refused, the manifest not kept
        _files, other_manifest, other_sums = release_files(PATCH)
        gh.publish(PATCH2, manifest=other_manifest, sums=other_sums)
        cache = Cache()
        r = run_check(UpdateSettings(), __version__, "wheel", cache, api=gh.url, site=gh.url)
        assert r["state"] == "failed" and r["problems"][0]["code"] == "version-differs", r
        assert r["problems"][0]["args"] == [PATCH, PATCH2], r["problems"]
        assert cache.manifest == b"" and cache.sums == b"" and cache.tag == f"v{PATCH2}"
        # a folder's manifest over its size limit
        big = mirror(tmp, MINOR, "big")
        with open(os.path.join(big, MANIFEST), "ab") as fh:
            fh.write(b" " * (MANIFEST_MAX_BYTES + 1))
        r = run_check(UpdateSettings(sources=[UpdateSource("folder", path=big)],
                                     require_github_match=False), __version__, "wheel", Cache())
        assert r["state"] == "failed" and "is larger than" in r["sources"][0]["error"], r
        # GitHub's manifest of a folder's release can't be read: unverified, "unreadable"
        gh.publish(MINOR, manifest=b"{not json")
        folder = mirror(tmp, MINOR)
        r = run_check(UpdateSettings(sources=[UpdateSource("folder", path=folder)]),
                      __version__, "wheel", Cache(), api=gh.url, site=gh.url)
        assert r["state"] == "unverified" and r["verification"]["github"] == "unreadable", r
        assert problems(r) == ["manifest-invalid"] and r["problems"][0]["args"][0] == \
            f"GitHub v{MINOR}", r["problems"]
    print("the check: a 304 that names no release drops the ETag; a manifest of another "
          "version; a folder's manifest too large; GitHub's manifest unreadable "
          "(unverified)  OK")


# ---------------------------------------------------------------------------- policy
def _utc(t: tuple) -> float:
    return float(calendar.timegm(t[:6] + (0, 0, 0)))


def test_window_settings():
    now = _utc((2026, 12, 14, 12, 0, 0))   # a Monday, 12:00 UTC
    day = 86400.0
    # (days: Mondays only, an unknown day left out; the next one is a week later)
    for start, length, hm, minutes in (("25:00", 90, (2, 0), 90), ("ab", 90, (2, 0), 90),
                                       ("02:61", 90, (2, 0), 90), ("04:30", "90", (4, 30), 60),
                                       ("04:30", True, (4, 30), 60), ("04:30", 5, (4, 30), 15)):
        w = types.SimpleNamespace(days=["mon", "nope"], start=start, length_min=length)
        nxt = policy.next_window(w, now, localtime=time.gmtime, mktime=_utc)
        begins = _utc((2026, 12, 21, *hm, 0))
        assert (nxt.start, nxt.end) == (begins, begins + minutes * 60), (start, length, nxt)
    # local times that never come (a clock that always says the same): a week later
    w = types.SimpleNamespace(days=[], start="03:00", length_min=30)
    nxt = policy.next_window(w, now, localtime=time.gmtime, mktime=lambda _t: 0.0)
    assert (nxt.start, nxt.end) == (now + 7 * day, now + 7 * day + 30 * 60), nxt
    assert policy.window_at(w, now, localtime=time.gmtime, mktime=lambda _t: 0.0) is None

    def broken(_t):
        raise OverflowError("timestamp out of range for platform time_t")
    assert policy.local_text(now, localtime=broken) == "?"
    assert policy.local_text(now, localtime=time.gmtime) == "2026-12-14 12:00"
    print("the window: a start or a length that can't be used reads as the default; local "
          "times that never come: a week later; a time that can't be shown is \"?\"  OK")


def test_ring_edges():
    now = 1_800_000_000.0
    report = policy.ring_report({
        "id": "e1", "name": "early-1", "version": PATCH2, "uptime_s": 7200,
        "caps": [policy.RING_CAP],
        "updates": {"ring": "early", "install": "idle", "latest": "",
                    "last": {"to": PATCH2, "state": "rolled-back", "at": 10.0},
                    "failed": [MINOR, "not a version", {"version": PATCH, "at": 5.0}, 7]}})
    assert report["failed"] == {MINOR: None, PATCH: 5.0}, report["failed"]
    assert report["last"] == {"to": PATCH2, "state": "rolled-back", "at": 10.0}
    rec, _changed = policy.observe(None, [report], now)
    # waited for: PATCH; the node runs PATCH2, whose own installation was rolled back
    g = policy.ring_gate(ring="main", wait_days=0, version=PATCH, record=rec, now=now,
                         localtime=time.gmtime)
    assert g.state == "held" and g.held_by == "early-1", g   # (it failed PATCH: its list)
    report2 = dict(report, failed={})
    rec, _changed = policy.observe(None, [report2], now)
    g = policy.ring_gate(ring="main", wait_days=0, version=PATCH, record=rec, now=now,
                         localtime=time.gmtime)
    assert g.state == "waiting" and g.early[0]["state"] == "rolled-back", g
    assert "early-1 (was rolled back)" in g.why and g.waiting_for == ("early-1",), g.why
    # root's updater: the same folder written another way is the one it trusts
    trusted = [{"kind": "folder", "path": "/srv/updates/ser2netweb"}]
    for where, ok in (("/srv/updates/ser2netweb/", True),
                      ("/srv/updates/other/../ser2netweb", True),
                      ("/srv/updates/./ser2netweb", True), ("/srv/updates/other", False)):
        assert policy.root_trusts({"kind": "folder", "where": where}, {}, trusted) is ok, where
    print("the ring: failed versions as plain versions; a node that runs a newer version "
          "whose installation was rolled back; root's updater and a folder written another "
          "way  OK")


# ---------------------------------------------------------------------------- guards
class _Raises:
    def __call__(self, *_a, **_kw):
        raise RuntimeError("can't tell now")


def test_guards_cant_tell():
    cfg = types.SimpleNamespace(mappings=[], can_buses=[])
    st = types.SimpleNamespace(config=cfg, live_changes=_Raises())
    assert guards.live_count(st) == 0 and guards.live_changes_text(st) == ""
    assert guards.busy(st) == []
    # bootloader environment: jobs and power-on requests that can't be read stop nothing
    st.bootenv = types.SimpleNamespace(listing=_Raises(),
                                       power=types.SimpleNamespace(all_pending=_Raises()))
    assert guards.busy(st) == []
    st.bootenv = types.SimpleNamespace(
        listing=lambda: [{"state": "done", "mapping_name": "x"}],
        power=types.SimpleNamespace(all_pending=lambda: {
            "m1": {"mapping_name": "Rack 4"}, "m2": {}}))
    with i18n.english():
        got = guards.busy(st)
    assert got == [
        "Mapping “Rack 4”: a power-on request of a two-step reset is not answered yet (the "
        "board may be powered off).",
        "Mapping “m2”: a power-on request of a two-step reset is not answered yet (the board "
        "may be powered off)."], got
    # console jobs: a transfer or a sequence cut in the middle; not a repeating command, and
    # a bootloader job only once
    st.sequences = types.SimpleNamespace(listing=_Raises())
    assert len(guards.busy(st)) == 2
    st.sequences = types.SimpleNamespace(listing=lambda: [
        {"kind": k, "state": s, "mapping_name": "Rack 4", "title": k} for k, s in (
            ("transfer", "running"), ("sequence", "queued"), ("repeat", "running"),
            ("bootenv", "running"), ("sequence", "done"))])
    with i18n.english():
        assert guards.busy(st)[2:] == [
            "Mapping “Rack 4”: a console job is running (transfer).",
            "Mapping “Rack 4”: a console job is running (sequence)."], guards.busy(st)
    del st.sequences
    token = i18n.set_language("tr")
    try:
        tr = guards.busy(st)
    finally:
        i18n.reset(token)
    assert len(tr) == 2 and "Rack 4" in tr[0] and tr[0] != got[0], tr
    # the clients: a supervisor that can't tell counts none
    st.supervisor = types.SimpleNamespace(all_status=_Raises())
    assert guards.counts(st) == {"clients": 0, "can_clients": 0}
    st.supervisor = types.SimpleNamespace(all_status=lambda: {
        "a": {"client_count": 2}, "b": {"client_count": True}, "c": "odd"})
    assert guards.counts(st) == {"clients": 2, "can_clients": 0}
    # the check of itself: what runs is noted, also when the live changes can't be read
    st.supervisor = types.SimpleNamespace(all_status=lambda: {
        "m1": {"state": "running"}, "m2": {"state": "stopped"}})
    assert selfcheck.snapshot(st) == {"mappings": ["m1"], "can_buses": []}
    st.live_changes = lambda: types.SimpleNamespace(mappings=["m1"], can_buses=[])
    assert selfcheck.snapshot(st) == {"mappings": [], "can_buses": []}, "a live change: left out"
    print("a state that can't tell (live changes, bootloader jobs, power-on requests, "
          "clients) stops no update; an open power-on request is listed, in both "
          "languages; the snapshot without live changes  OK")


def test_howto_unknown_kind():
    h = howto.howto(PATCH, kind="something-new", platform="linux")
    assert (h.kind, h.label, h.steps, h.commands) == ("something-new", "something-new", [], [])
    assert h.guide.endswith("/docs/user-guide/install.md"), h.guide
    print("howto: a kind it does not know has no steps, only the guide  OK")


# ---------------------------------------------------------------------------- the texts
def test_refusal_texts():
    def texts():
        return ([updates_view.reason_text(r, {"where": "plant-2"})
                 for r in ("minor", "major", "relay", "unchecked", "unverified", "x")],
                [updates_view.refusal_text(InstallRefused(code, "the detail", busy=busy), PATCH)
                 for code, busy in (("off", None), ("busy", ["a capture"]), ("busy", None),
                                    ("not-found", None), ("approval-needed", None),
                                    ("not-installable", None))],
                [updates_view.approval_refusal_text(InstallRefused(code, "d"), PATCH)
                 for code in ("off", "not-auto", "not-needed", "not-found")])
    with i18n.english():
        reasons, installs, approvals = texts()
    assert reasons == ["a minor release", "a major release",
                       "verified only by the cluster node plant-2", "not compared with GitHub",
                       "not verified", "not verified"], reasons
    assert installs == [
        "Updates are off: nothing is installed.",
        "Installing now would interrupt what is listed below: tick “Install anyway” to go on.",
        "An update is being downloaded or installed already, or waits for a restart of "
        "ser2netweb.",
        f"ser2netweb {PATCH} is not the release the update check offers now: see the status "
        "below.",
        f"ser2netweb {PATCH} could not be verified completely: tick the approval to install it.",
        "This installation can’t install the update by itself: the detail"], installs
    assert approvals == [
        "Updates are off: nothing is approved.",
        "Approvals are for the mode Automatic: in this mode an admin installs a release with "
        "Install.",
        f"ser2netweb {PATCH} needs no approval: it is installed in the maintenance window by "
        "itself.",
        f"ser2netweb {PATCH} is not the release the update check offers now: see the status "
        "below."], approvals
    token = i18n.set_language("tr")
    try:
        tr = texts()
    finally:
        i18n.reset(token)
    for english, turkish in zip((reasons, installs, approvals), tr, strict=True):
        assert len(turkish) == len(english) and all(t for t in turkish)
        assert [t for t, e in zip(turkish, english, strict=True) if t == e] == [], turkish
    assert "plant-2" in tr[0][2] and PATCH in tr[1][3] and "the detail" in tr[1][5]

    # the REST API's JSON reading: a body limit's error passes through, not "invalid_json"
    from starlette.exceptions import HTTPException

    class TooLarge:
        async def body(self):
            return b'{"version": "x"}'

        async def json(self):
            raise HTTPException(status_code=413, detail="the body is too large")
    try:
        asyncio.run(updates_view._json_object(TooLarge(), required=True))
    except HTTPException as e:
        assert e.status_code == 413
    else:
        raise AssertionError("taken as a JSON object")
    print("the texts: every reason an approval is needed for, every refusal of an install "
          "and of an approval, in English and Turkish; a body limit's error passes through  OK")


class FakeInstaller(install.Installer):
    def __init__(self, ok=True, why="", restarts=False):
        super().__init__(kind=install.PIP, restarts=restarts)
        self.ok, self.why = ok, why
        self.calls: list = []

    def available(self):
        return self.ok, "" if self.ok else self.why

    def begin(self, data_dir, request):
        self.calls.append(request)


@contextlib.contextmanager
def installer(fake):
    kept = install.installer_for
    install.installer_for = lambda state, **kw: fake
    try:
        yield fake
    finally:
        install.installer_for = kept


def _sign_in(a: App, user: str) -> str:
    st, h, _ = a.call("POST", "/login", fields={"username": user, "password": PW, "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, st
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def test_settings_forms():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        folder = mirror(tmp, PATCH)
        gh.publish(PATCH)
        hashed = auth.hash_password(PW)
        config = {
            "users": [{"username": u, "password_hash": hashed, "role": r, "pwd_version": 1}
                      for u, r in (("admin", "admin"), ("op", "operator"))],
            "api_tokens": [{"id": "0" * 15 + "1", "name": "admin", "role": "admin",
                            "sha256": auth.hash_token(TOKEN), "created": 1700000000,
                            "expires": 0}],
            "updates": {"mode": "off", "sources": [{"kind": "folder", "path": folder}],
                        "require_github_match": False}}
        fake = FakeInstaller(ok=False, why="the environment is read-only")
        with installer(fake), App(config) as a:
            a.state.updates.api = a.state.updates.site = gh.url
            admin, op = _sign_in(a, "admin"), _sign_in(a, "op")
            u = a.state.config.updates

            def post(form_path, cookie=admin, **fields):
                st, h, text = a.call("POST", f"/settings/updates/{form_path}",
                                     headers={"Cookie": cookie},
                                     fields={"_csrf": CSRF, "version": PATCH, **fields})
                if st != 303:
                    return st, text
                st2, _h, page = a.call("GET", "/settings", headers={"Cookie": cookie})
                assert st2 == 200
                return st, page

            # an operator: neither form
            for form_path in ("install", "approve"):
                st, text = post(form_path, cookie=op)
                assert st == 403 and "admin" in text, (form_path, st)
            # updates off
            st, page = post("install")
            assert st == 303 and "Updates are off: nothing is installed." in page
            st, page = post("approve")
            assert st == 303 and "Updates are off: nothing is approved." in page
            # the mode notify: found, but not the version asked for; not installable here
            u.mode = "notify"
            st, _h, _t = a.call("POST", "/api/v1/updates", json_body={},
                                headers={"Authorization": f"Bearer {TOKEN}"})
            assert st == 200 and a.state.updates.offered()["latest"]["version"] == PATCH
            st, page = post("approve")
            assert "Approvals are for the mode Automatic" in page, page[-2000:]
            st, page = post("install", version=MINOR)
            assert f"ser2netweb {MINOR} is not the release the update check offers now" in page
            st, page = post("install")
            assert "This installation can’t install the update by itself: the environment " \
                   "is read-only" in page
            assert not fake.calls
            # the mode auto, the release compared with GitHub's: it needs no approval
            u.mode, u.require_github_match = "auto", True
            a.state.updates._manual_at = 0.0   # ("Check now" again at once)
            st, _h, _t = a.call("POST", "/api/v1/updates", json_body={},
                                headers={"Authorization": f"Bearer {TOKEN}"})
            assert st == 200
            offered = a.state.updates.offered()
            assert offered["state"] == "available" and \
                offered["verification"]["github"] == "match", offered
            st, page = post("approve")
            assert f"ser2netweb {PATCH} needs no approval: it is installed in the maintenance " \
                   "window by itself." in page
            assert not [r for r in a.state.read_audit() if r["action"] == "update_approve"]
            # installed in place, waiting for a restart: a second install is busy
            fake.ok = True
            a.loop.run_until_complete(a.state.updates.wait_installing())   # (the mode's download)
            st, page = post("install")
            assert st == 303 and f"The installation of ser2netweb {PATCH} has started" in page
            a.loop.run_until_complete(a.state.updates.wait_installing())
            assert len(fake.calls) == 1 and \
                a.state.updates.install_status()["state"] == "waiting-restart"
            st, page = post("install")
            assert "An update is being downloaded or installed already, or waits for a " \
                   "restart of ser2netweb." in page
            a.loop.run_until_complete(a.state.updates.stop())
    print("Settings -> Updates: why an install or an approval was refused (off, not "
          "offered, not installable, busy, not in the mode auto, no approval needed), for an "
          "admin; 403 for an operator  OK")


def main():
    test_staged_files()
    test_folder_file_short()
    test_attestation_asked_again()
    test_fetch_kinds()
    test_check_answers()
    test_window_settings()
    test_ring_edges()
    test_guards_cant_tell()
    test_howto_unknown_kind()
    test_refusal_texts()
    test_settings_forms()
    print("\nPASS: the edges of the update modules")


if __name__ == "__main__":
    main()
