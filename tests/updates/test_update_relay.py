"""The cluster relay of updates (ser2netweb/updates/relay.py, the `peer` source of check.py and
stage.py, GET /api/cluster/update and /api/cluster/update/file/<version>/<name>): a node in
the mode download keeps, beside its own, the files the other nodes need of the release it
verified and serves them to them; a node whose source is `peer <node>` takes the release
from there. The nodes run in this process (uvicorn on 127.0.0.1, an event loop each), linked
by manual peers (no broadcast, no other address: no network namespace is needed), with a
stand-in for GitHub on 127.0.0.1 (tests/_fake_github.py): the real GitHub is never asked.

  * what is relayed: the files of the manifest keys the peers report ("asset", with an
    installer that installs by itself, a mode other than off and an older version), each
    with the manifest's size and SHA-256, from GitHub only with its attestation (one that
    GitHub refuses is not tried again, one that can't be asked now is); one version (a
    newer one removes it), a bounded total, this node's staged file copied instead of
    fetched; never a release that came from another node or whose files don't agree;
    what a peer may fetch: only the version relayed, only a name its manifest lists that
    is there with its size, never through a link; the vouch: attested / match / none;
  * the peer source: GitHub's manifest the same -> available; another -> refused; GitHub
    out of reach -> the relay's vouch makes it available ("relay": "vouched"), no vouch ->
    unverified; trusted as configured without require_github_match; an older or the same
    version is not offered; a node without this installation's file, one that relays
    nothing, one that can't be found; a relay's answer that can't be read; a check that
    waits for a node comes again soon;
  * two nodes: A (from GitHub) relays the file B needs; B, without GitHub, finds the
    release through `peer A` (by its name or its id), downloads it from A and stages it
    with the vouch (without one: unverified, for an admin's approval; with GitHub: its
    manifest compared); B asking for a file A does not keep makes A fetch it, and B checks
    again soon; a file changed on the relay is refused; the routes answer only a
    request signed with the cluster key (not one without, with another key, a user's
    session or an API token), never a name the manifest does not list or another
    version; a node that only takes the raw key is never sent it for a release; the
    relay stops with the mode notify;
  * Settings -> Updates of the Linux binary under systemd: root's installer trusts no
    cluster node, and the page says so.

Run: python3 tests/updates/test_update_relay.py
"""
import asyncio
import base64
import contextlib
import hashlib
import http.server
import json
import logging
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request

import uvicorn
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._fake_github import FakeGitHub, release_files
from tests._server import Browser, free_port

from ser2netweb import __version__
from ser2netweb.config import AppConfig, ConfigStore, UpdateSettings, UpdateSource
from ser2netweb.engine.cluster import (AUTH_HEADER, KEY_HEADER, canonical_target, format_auth,
                                       parse_auth, reply_mac, request_mac)
from ser2netweb.state import LOG_STDOUT_ENV, AppState
from ser2netweb.updates import MANIFEST, SUMS, install, relay, service, stage
from ser2netweb.updates.check import Cache, Found, run_check
from ser2netweb.updates.manifest import parse, parse_sums
from ser2netweb.updates.net import FetchError
from ser2netweb.updates.version import parse as parse_v
from ser2netweb.web.auth import hash_password, hash_token
from ser2netweb.web.server import build_app

os.environ.setdefault(LOG_STDOUT_ENV, "off")   # (the nodes' logs: in their all.log)
V = parse_v(__version__)
PATCH =f"{V.major}.{V.minor}.{V.patch + 1}"
MINOR = f"{V.major}.{V.minor + 1}.0"
MAJOR = f"{V.major + 1}.0.0"
KEY = "relay-test-cluster-key"
PW = "relay-test-pass-1"
TOKEN = "s2n_relay-test-admin-token"
A_ID, B_ID = "relaynodea000001", "relaynodeb000002"


def names_of(version: str) -> dict[str, str]:
    m = parse(release_files(version)[1])
    return {k: a.name for k, a in m.assets.items()}


def write_release(folder: str, version: str, size: int = 2048) -> tuple[dict, bytes, bytes]:
    files, manifest, sums = release_files(version, size)
    os.makedirs(folder, exist_ok=True)
    for name, data in {**files, MANIFEST: manifest, SUMS: sums}.items():
        with open(os.path.join(folder, name), "wb") as fh:
            fh.write(data)
    return files, manifest, sums


def found_of(manifest: bytes, sums: bytes) -> Found:
    return Found(parse(manifest), parse_sums(sums), raw_manifest=manifest, raw_sums=sums)


def dead_url() -> str:
    """An address on 127.0.0.1 nothing listens on: GitHub out of reach."""
    return f"http://127.0.0.1:{free_port()}"


# ---------------------------------------------------------------------------- relay.keep
def test_keep():
    with tempfile.TemporaryDirectory() as tmp:
        share = os.path.join(tmp, "share")
        files, manifest, sums = write_release(share, MINOR)
        data = os.path.join(tmp, "data")
        os.makedirs(data)
        source = UpdateSource("folder", path=share)
        n = names_of(MINOR)
        linux, win, wheel = n["linux-x64"], n["windows-x64"], n["wheel"]
        said = []
        kept = relay.keep(data, source, found_of(manifest, sums),
                          {"sums": "ok", "github": "match"},
                          ["linux-x64", "windows-x64", "nosuchkey", "linux-x64"], Cache(),
                          say=said.append)
        folder = relay.relay_dir(data, MINOR)
        assert kept["version"] == MINOR and kept["vouch"]["github"] == "match", kept
        assert kept["source"] == {"kind": "folder", "where": share}
        assert set(kept["files"]) == {linux, win}, kept
        assert kept["files"][linux] == {"key": "linux-x64", "size": len(files[linux]),
                                        "sha256": hashlib.sha256(files[linux]).hexdigest()}
        assert sorted(os.listdir(folder)) == sorted([MANIFEST, SUMS, "relay.json", linux, win])
        for name, want in ((linux, files[linux]), (MANIFEST, manifest), (SUMS, sums)):
            with open(os.path.join(folder, name), "rb") as fh:
                assert fh.read() == want, name
        assert any("has no file nosuchkey" in line for line in said), said
        assert sum("is kept for other cluster nodes" in line for line in said) == 2, said

        # what a peer is told, and what it may fetch
        offer = relay.offer(data)
        assert offer["version"] == MINOR and offer["files"] == sorted([linux, win])
        assert base64.b64decode(offer["manifest"]) == manifest
        assert base64.b64decode(offer["sums"]) == sums
        assert offer["vouch"]["github"] == "match" and offer["vouch"]["at"] > 0
        assert relay.read_offer(json.loads(json.dumps(offer)))["manifest"] == manifest
        fh, size = relay.open_file(data, MINOR, linux)
        assert size == len(files[linux]) and b"".join(relay.chunks(fh, size)) == files[linux]
        assert fh.closed
        for version, name in ((PATCH, linux), (MINOR, n["sdist"]), (MINOR, "evil.exe"),
                              (MINOR, "../" + linux), (MINOR, "relay.json"), (MINOR, MANIFEST),
                              (MINOR, SUMS), ("latest", linux), ("v" + MINOR, linux),
                              (MINOR, ""), (MINOR, ".hidden"), (MINOR, linux + "/")):
            assert relay.open_file(data, version, name) is None, (version, name)
        # a file of another size, a link in its place: neither offered nor sent
        path = os.path.join(folder, win)
        with open(path, "ab") as fh:
            fh.write(b"!")
        assert win not in relay.offer(data)["files"] and relay.open_file(data, MINOR, win) is None
        os.remove(path)
        os.symlink(os.path.join(share, win), path)
        assert win not in relay.offer(data)["files"] and relay.open_file(data, MINOR, win) is None
        # again: what is there stays, the link is replaced by the file
        kept = relay.keep(data, source, found_of(manifest, sums), {"github": "match"},
                          ["windows-x64"], Cache())
        assert set(kept["files"]) == {linux, win} and not os.path.islink(path)
        assert relay.open_file(data, MINOR, win) is not None
        # a leftover of a download that was cut off goes
        with open(os.path.join(folder, wheel + ".part"), "wb") as fh:
            fh.write(b"x")
        kept = relay.keep(data, source, found_of(manifest, sums), {"github": "skipped"}, [],
                          Cache())
        assert not os.path.exists(os.path.join(folder, wheel + ".part"))
        assert kept["vouch"]["github"] == "", "not compared with GitHub: no vouch"
        assert relay.offer(data)["vouch"]["github"] == ""

        # the files relayed have a bound
        kept_max = relay.RELAY_MAX_BYTES
        relay.RELAY_MAX_BYTES = len(files[linux]) + len(files[win]) + 100
        try:
            said = []
            kept = relay.keep(data, source, found_of(manifest, sums), {}, ["wheel"], Cache(),
                              say=said.append)
            assert wheel not in kept["files"] and any("would be more than" in s for s in said)
        finally:
            relay.RELAY_MAX_BYTES = kept_max
        # this node's own (staged) file: copied, not fetched; one that is not the
        # manifest's: fetched from the source instead
        own = os.path.join(tmp, "own-" + wheel)
        shutil.copy(os.path.join(share, wheel), own)
        os.remove(os.path.join(share, wheel))
        kept = relay.keep(data, source, found_of(manifest, sums), {}, ["wheel"], Cache(),
                          local={wheel: own})
        assert wheel in kept["files"]
        os.remove(os.path.join(folder, wheel))
        with open(own, "r+b") as fh:
            fh.write(b"X")
        said = []
        kept = relay.keep(data, source, found_of(manifest, sums), {}, ["wheel"], Cache(),
                          local={wheel: own}, say=said.append)
        assert wheel not in kept["files"] and any("not relayed now" in s for s in said), said

        # what can't be relayed: a release from another node, files that don't agree
        for bad_source, bad_sums, why in (
                (UpdateSource("peer", node="x"), sums, "is not relayed"),
                (source, release_files(MINOR, 1024)[2], "do not agree")):
            try:
                relay.keep(data, bad_source, found_of(manifest, bad_sums), {}, [], Cache())
            except relay.RelayError as e:
                assert why in str(e), e
            else:
                raise AssertionError("relayed")
        assert relay.offer(data)["version"] == MINOR, "what was relayed stays"

        # a newer release replaces it: one version is kept
        share2 = os.path.join(tmp, "share2")
        files2, manifest2, sums2 = write_release(share2, MAJOR)
        relay.keep(data, UpdateSource("folder", path=share2), found_of(manifest2, sums2), {},
                   ["linux-x64"], Cache())
        assert os.listdir(relay.relay_root(data)) == [MAJOR]
        assert relay.offer(data)["version"] == MAJOR and relay.open_file(data, MINOR, linux) is None
        relay.drop(data, MINOR)
        assert relay.offer(data)["version"] == MAJOR
        relay.drop(data, MAJOR)
        assert relay.offer(data) == relay.nothing() and relay.kept(data) is None
        relay.keep(data, UpdateSource("folder", path=share2), found_of(manifest2, sums2), {}, [],
                   Cache())
        relay.remove_all(data)
        assert os.listdir(relay.relay_root(data)) == [] and relay.offer(data)["version"] == ""
        # a relay.json that says something else is not read
        relay.keep(data, UpdateSource("folder", path=share2), found_of(manifest2, sums2), {}, [],
                   Cache())
        rj = os.path.join(relay.relay_dir(data, MAJOR), "relay.json")
        for change in ({"version": MINOR}, {"vouch": {"github": "trust me", "at": 1}},
                       {"files": {"../x": {"key": "a", "sha256": "0" * 64, "size": 1}}},
                       {"source": {"kind": "peer", "where": "x"}}):
            good = install.read_json(rj)
            install.write_json(rj, {**good, **change})
            assert relay.kept(data) is None, change
            install.write_json(rj, good)
        assert relay.kept(data) is not None
    print("relay: the files of the keys asked for, each the manifest's; what a peer may fetch "
          "(the version relayed, names its manifest lists that are there with their size, no "
          "link); the vouch; a bound; this node's own file copied; never a release from "
          "another node or whose files don't agree; one version kept  OK")


def test_keep_github():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        every = gh.publish(MINOR)
        n = names_of(MINOR)
        linux, win = n["linux-x64"], n["windows-x64"]
        # GitHub won't attest one file: that one is not relayed, and not tried again
        gh.attestations.pop(hashlib.sha256(every[win]).hexdigest())
        found = found_of(every[MANIFEST], every[SUMS])
        cache, said, skip = Cache(), [], set()
        kept = relay.keep(tmp, UpdateSource("github"), found, {"sums": "ok"},
                          ["linux-x64", "windows-x64"], cache, api=gh.url, site=gh.url,
                          say=said.append, skip=skip)
        assert set(kept["files"]) == {linux} and kept["vouch"]["github"] == "attested", kept
        assert skip == {win} and any(win in s and "not relayed:" in s for s in said), said
        paths = [p for _m, p, _h in gh.requests]
        sha = {name: hashlib.sha256(d).hexdigest() for name, d in every.items()}
        attest = "/repos/haliskilic/ser2netweb/attestations/sha256:"
        assert attest + sha[MANIFEST] in paths and attest + sha[linux] in paths, paths
        assert f"/files/v{MINOR}/{linux}" in paths and f"/files/v{MINOR}/{win}" not in paths
        n_asked = len(gh.requests)
        relay.keep(tmp, UpdateSource("github"), found, {"attestation": "ok"},
                   ["linux-x64", "windows-x64"], cache, api=gh.url, site=gh.url, skip=skip)
        assert len(gh.requests) == n_asked, "nothing asked again: attested, or refused"
        # one that can't be asked now (the API's limit) is tried again later
        gh.attest(sha[win], f"v{MINOR}")
        gh.rate_limited_until = time.time() + 600
        said = []
        kept = relay.keep(tmp, UpdateSource("github"), found, {"attestation": "ok"},
                          ["windows-x64"], Cache(), api=gh.url, site=gh.url, say=said.append)
        assert win not in kept["files"] and any("not relayed now" in s for s in said), said
        gh.rate_limited_until = 0
        kept = relay.keep(tmp, UpdateSource("github"), found, {"attestation": "ok"},
                          ["windows-x64"], Cache(), api=gh.url, site=gh.url)
        assert set(kept["files"]) == {linux, win}
        # the manifest's own attestation is required: without it nothing changes
        gh.publish(MAJOR, attest=False)
        major = gh.releases[f"v{MAJOR}"]["files"]
        try:
            relay.keep(tmp, UpdateSource("github"), found_of(major[MANIFEST], major[SUMS]), {},
                       ["linux-x64"], Cache(), api=gh.url, site=gh.url)
        except relay.RelayError as e:
            assert "no attestation" in str(e), e
        else:
            raise AssertionError("relayed without the manifest's attestation")
        assert relay.offer(tmp)["version"] == MINOR
    print("relay from GitHub: every file with its attestation (refused: not tried again; "
          "can't be asked: later), the manifest's too; vouch attested  OK")


class FakeCluster:
    """What relay.wanted() asks of a ClusterDiscovery: the targets, their answers."""

    def __init__(self, answers):
        self.answers = answers   # [(target, payload or an exception)]

    def all_targets(self):
        return [t for t, _a in self.answers]

    async def fetch_peer(self, target, timeout=2.5):
        answer = next(a for t, a in self.answers if t is target)
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_wanted():
    def node(name, version=__version__, **updates):
        u = {"mode": "download", "asset": "linux-x64", "installer": "linux-systemd", **updates}
        return ({"ip": "10.0.0.9", "port": 8080}, {"name": name, "version": version,
                                                    "updates": u})
    answers = [node("b"), node("c", asset="windows-x64", installer="windows-service"),
               node("d", installer="pip", mode="notify"), node("off", mode="off"),
               node("deb", asset="deb-amd64", installer=""), node("done", version=MINOR),
               node("newer", version=MAJOR), node("pre", version="no version"),
               node("odd", asset="../x"), node("odd2", asset=5), node("odd3", installer=None),
               ({"ip": "10.0.0.8"}, {"name": "old", "version": "3.2.0"}),
               ({"ip": "10.0.0.7"}, None), ({"ip": "10.0.0.6"}, OSError("gone")),
               ({"ip": "10.0.0.5"}, {"version": __version__, "updates": {
                   "mode": "auto", "asset": "wheel", "installer": "pip"}})]
    got = asyncio.run(relay.wanted(FakeCluster(answers), MINOR))
    assert got == {"linux-x64": ["b", "d"], "windows-x64": ["c"], "wheel": ["10.0.0.5"]}, got
    assert asyncio.run(relay.wanted(FakeCluster([]), MINOR)) == {}
    print("the peers' files: a mode other than off, an installer that installs by itself, an "
          "older version, a key that can be one  OK")


# ---------------------------------------------------------------------------- the peer source
class FakePeers:
    """relay.Peers as check.py uses it: info(node) answers `offer` (or raises)."""

    def __init__(self, offer=None, error=None):
        self.offer, self.error, self.asked = offer, error, []

    def info(self, node):
        self.asked.append(node)
        if self.error:
            raise FetchError(self.error)
        return self.offer

    def says(self, local):
        """The node's /api/cluster/local answer, as check.py asks it."""
        async def fetch_peer(_target, timeout=2.5):
            return local

        async def find(_node):
            return {}
        self.cluster, self.timeout = types.SimpleNamespace(fetch_peer=fetch_peer), 1.0
        self._find, self._call = find, lambda coro, _timeout: asyncio.run(coro)


def offer_of(version, vouch="attested", files=None, size=2048, sums=None):
    rel_files, manifest, rel_sums = release_files(version, size)
    return {"version": version, "manifest": manifest, "sums": rel_sums if sums is None else sums,
            "files": sorted(rel_files) if files is None else files,
            "vouch": {"github": vouch, "at": 1700000000.0}}


def test_peer_source():
    def peer_check(peers, current=__version__, gh=None, key="linux-x64", **settings):
        site = gh.url if gh is not None else dead_url()
        return run_check(UpdateSettings(sources=[UpdateSource("peer", node="relay-a")],
                                        **settings), current, key, Cache(), api=site, site=site,
                         peers=peers)

    def codes(r):
        return [p["code"] for p in r["problems"]]

    # GitHub out of reach: the vouch decides
    for vouch in ("attested", "match"):
        peers = FakePeers(offer_of(MINOR, vouch))
        r = peer_check(peers)
        assert peers.asked == ["relay-a"]
        assert r["state"] == "available" and r["source"] == {"kind": "peer", "where": "relay-a"}
        assert r["verification"] == {"sums": "ok", "relay": "vouched", "github": "unreachable"}, r
        assert codes(r) == ["peer-vouched"] and r["problems"][0]["args"][0] == "peer relay-a", r
        assert r["latest"]["version"] == MINOR and r["latest"]["kind"] == "minor"
        assert not service._waits_for_peer(r)
    r = peer_check(FakePeers(offer_of(MINOR, "")))
    assert r["state"] == "unverified" and r["verification"]["relay"] == "none", r
    assert codes(r) == ["github-unreachable"], r
    with FakeGitHub() as gh:
        gh.publish(MINOR)
        # GitHub reachable: its manifest must be the same, whatever the relay says
        for vouch in ("attested", ""):
            r = peer_check(FakePeers(offer_of(MINOR, vouch)), gh=gh)
            assert r["state"] == "available" and r["verification"]["github"] == "match", r
            assert r["problems"] == [], r
        r = peer_check(FakePeers(offer_of(MINOR, "attested", size=1024)), gh=gh)
        assert r["state"] == "rejected" and codes(r) == ["github-mismatch"], r
        r = peer_check(FakePeers(offer_of(MAJOR, "attested")), gh=gh)
        assert r["state"] == "rejected" and codes(r) == ["github-missing"], r
        # trusted as configured without require_github_match: GitHub not asked
        n = len(gh.requests)
        r = peer_check(FakePeers(offer_of(MINOR, "")), gh=gh, require_github_match=False)
        assert r["state"] == "available" and r["verification"] == {
            "sums": "ok", "relay": "none", "github": "skipped"}, r
        assert len(gh.requests) == n
    # never an older or the same version
    for current in (MINOR, MAJOR):
        r = peer_check(FakePeers(offer_of(MINOR)), current=current)
        assert r["state"] == "current", r
    # the node does not have this installation's file: said, and asked again soon
    r = peer_check(FakePeers(offer_of(MINOR, files=[names_of(MINOR)["wheel"]])))
    assert r["state"] == "available" and "asset-missing" in codes(r), r
    assert service._waits_for_peer(r)
    # SHA256SUMS that does not agree with the manifest: refused
    r = peer_check(FakePeers(offer_of(MINOR, sums=release_files(MINOR, 1024)[2])))
    assert r["state"] == "rejected" and "sums-differ" in codes(r), r
    # it relays nothing (yet): the next source is asked, or the check waits for it
    r = peer_check(FakePeers(relay.read_offer(relay.nothing())))
    assert r["state"] == "failed" and codes(r) == ["peer-nothing"] and service._waits_for_peer(r)
    # ... a node that is up to date itself has nothing to relay: up to date here too, unless
    # another source answers, or it runs a newer version
    for version, state, want in ((__version__, "current", "current"), (MINOR, "current",
                                 "failed"), (__version__, "pending", "failed")):
        peers = FakePeers(relay.read_offer(relay.nothing()))
        peers.says({"version": version, "updates": {"state": state}})
        r = peer_check(peers)
        assert r["state"] == want, (r["state"], version, state)
    peers.says({"version": __version__, "updates": {"state": "current"}})
    with FakeGitHub() as gh:
        gh.publish(MINOR)
        r = run_check(UpdateSettings(sources=[UpdateSource("peer", node="relay-a"),
                                              UpdateSource()]), __version__, "linux-x64",
                      Cache(), api=gh.url, site=gh.url, peers=peers)
        assert r["state"] == "available" and r["source"]["kind"] == "github", r
    r = peer_check(peers)
    assert r["latest"] == {"version": __version__} and r["problems"] == [] and \
        r["sources"] == [{"kind": "peer", "where": "relay-a", "state": "answered"}], r
    r = peer_check(FakePeers(error="no cluster node with the ID or name relay-a answers"))
    assert r["state"] == "failed" and r["sources"][0]["state"] == "failed" and \
        "no cluster node" in r["sources"][0]["error"] and not service._waits_for_peer(r), r
    # a version the manifest does not have
    bad = offer_of(MINOR)
    bad["version"] = PATCH
    r = peer_check(FakePeers(bad))
    assert r["state"] == "failed" and codes(r) == ["version-differs"], r

    # what a relay's answer must be
    raw = {"version": MINOR, "manifest": base64.b64encode(b"{}").decode(),
           "sums": base64.b64encode(b"x").decode(), "files": ["a.bin"],
           "vouch": {"github": "attested", "at": 5}}
    assert relay.read_offer(raw)["vouch"] == {"github": "attested", "at": 5}
    assert relay.read_offer({**raw, "vouch": {"github": "trust me", "at": -1}})["vouch"] == {
        "github": "", "at": 0}
    assert relay.read_offer({**raw, "vouch": "yes"})["vouch"]["github"] == ""
    for change in ({"version": "v" + MINOR}, {"version": MINOR + "-rc.1"}, {"version": None},
                   {"manifest": "not base64!"}, {"manifest": 5},
                   {"sums": "A" * 200000}, {"files": ["../x"]}, {"files": "a.bin"},
                   {"files": [f"f{i}" for i in range(relay.FILES_MAX + 1)]}):
        try:
            relay.read_offer({**raw, **change})
        except FetchError:
            pass
        else:
            raise AssertionError(change)
    for nonsense in (None, [], "x"):
        try:
            relay.read_offer(nonsense)
        except FetchError:
            pass
        else:
            raise AssertionError(nonsense)
    print("peer source: GitHub's manifest the same -> available, another -> refused; GitHub "
          "out of reach -> the vouch decides (available / unverified); as configured without "
          "require_github_match; never an older version; a node without the file or with "
          "nothing; an answer that can't be read  OK")


# ---------------------------------------------------------------------------- two nodes
class Fake(install.Installer):
    """An installer that installs nothing (staging is what is tested here)."""

    def available(self):
        return True, ""

    def begin(self, data_dir, request):
        raise install.InstallError("not in this test")


@contextlib.contextmanager
def installer(fake):
    kept = install.installer_for
    install.installer_for = lambda state, **kw: fake
    try:
        yield fake
    finally:
        install.installer_for = kept


def _close_loggers():
    for name in list(logging.root.manager.loggerDict):
        if name == "ser2net" or name.startswith("ser2net."):
            lg = logging.getLogger(name)
            for h in list(lg.handlers):
                h.close()
                lg.removeHandler(h)


class Node:
    """A ser2netweb in this process: its web UI served on 127.0.0.1 by uvicorn on an event
    loop of its own (a thread), the cluster on with manual peers only; the test drives its
    update checker (run())."""

    def __init__(self, instance_id, name, peers, updates, port=None):
        self.port = port or free_port()
        self.tmp = tempfile.mkdtemp(prefix="s2n-relay-")
        cfg = {"instance_id": instance_id, "secret_key": secrets.token_hex(16),
               "admin_ui": {"bind_ip": "127.0.0.1", "port": self.port, "node_name": name},
               "users": [{"username": "admin", "password_hash": hash_password(PW),
                          "role": "admin", "pwd_version": 1}],
               "api_tokens": [{"id": "0" * 15 + "1", "name": "admin", "role": "admin",
                               "sha256": hash_token(TOKEN), "created": 1700000000,
                               "expires": 0}],
               "cluster": {"enabled": True, "key": KEY, "discovery": False,
                           "discovery_port": free_port(), "peers": peers},
               "updates": updates}
        self.state = AppState(ConfigStore(os.path.join(self.tmp, "config.json")),
                              AppConfig.from_dict(cfg))
        self.lines = []
        log = self.state.log
        self.state.log = lambda msg: (self.lines.append(msg), log(msg))[1]
        self.updates = self.state.updates
        self.loop = asyncio.new_event_loop()
        self.server = uvicorn.Server(uvicorn.Config(
            build_app(self.state), host="127.0.0.1", port=self.port, lifespan="off",
            log_config=None, log_level="warning", access_log=False))
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.serving = asyncio.run_coroutine_threadsafe(self.server.serve(), self.loop)
        end = time.monotonic() + 15
        while not self.server.started:
            assert time.monotonic() < end and not self.serving.done(), "the node did not start"
            time.sleep(0.05)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def run(self, coro, timeout=60.0):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def settle(self):
        """Until the download and the relay's pass under way have ended."""
        self.run(self.updates.wait_installing())
        self.run(self.updates.wait_relaying())

    def close(self):
        with contextlib.suppress(Exception):
            self.run(self.updates.stop())
        self.server.should_exit = True
        with contextlib.suppress(Exception):
            self.serving.result(15)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()
        _close_loggers()
        shutil.rmtree(self.tmp, ignore_errors=True)


def signed_get(node, path, key=KEY, to=A_ID, sender="testnode", headers=None):
    """GET `path` of `node` signed as a cluster node: (status, body, whether the reply is
    signed for this request)."""
    url = node.url + path
    parts = urllib.parse.urlsplit(url)
    target = canonical_target(urllib.parse.unquote(parts.path), parts.query)
    ts, nonce = f"{time.time():.3f}", secrets.token_hex(16)
    sig = request_mac(key, "GET", target, b"", sender, to, ts, nonce)
    auth = format_auth({"from": sender, "to": to, "ts": ts, "nonce": nonce, "sig": sig})
    return plain_get(node, path, {AUTH_HEADER: auth, **(headers or {})}, key, nonce)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kw):
        return None   # (as a cluster node's own requests: a redirect is an answer)


def plain_get(node, path, headers=None, key=KEY, nonce=""):
    req = urllib.request.Request(node.url + path, headers=headers or {})
    try:
        r = urllib.request.build_opener(_NoRedirect()).open(req, timeout=20)
    except urllib.error.HTTPError as e:
        r = e
    body = r.read()
    status = r.status if hasattr(r, "status") else r.code
    reply = parse_auth(r.headers.get(AUTH_HEADER)) or {}
    ok = bool(nonce) and bool(reply.get("sig")) and reply["sig"] == reply_mac(
        key, nonce, status, body, reply.get("id", ""), reply.get("now", ""))
    return status, body, ok


def test_two_nodes():
    a = b = None
    with FakeGitHub() as gh, installer(Fake(kind=install.PIP)):
        every = gh.publish(MINOR)
        n = names_of(MINOR)
        linux, wheel = n["linux-x64"], n["wheel"]
        port_a, port_b = free_port(), free_port()
        try:
            a = Node(A_ID, "relay-a", [f"127.0.0.1:{port_b}"],
                     {"mode": "download", "sources": ["github"]}, port_a)
            b = Node(B_ID, "plant-b", [f"127.0.0.1:{port_a}"],
                     {"mode": "download", "sources": [{"kind": "peer", "node": "relay-a"}]},
                     port_b)
            a.updates.api = a.updates.site = gh.url
            b.updates.api = b.updates.site = dead_url()     # B can't reach GitHub
            a.updates.asset_key = lambda: "wheel"           # A: a pip installation
            b.updates.asset_key = lambda: "linux-x64"       # B: the Linux binary
            b.run(b.updates.refresh(force=True))            # (B's installer: told to A)

            # nothing relayed yet: a peer is told so
            st, body, ok = signed_get(a, "/api/cluster/update")
            assert st == 200 and ok and json.loads(body) == relay.nothing(), (st, body)

            # A finds the release, stages its own file and keeps B's
            result = a.run(a.updates.check())
            assert result["state"] == "available", result
            a.settle()
            assert stage.read_staged(a.state.data_dir)["asset"]["name"] == wheel
            kept = relay.kept(a.state.data_dir)
            assert kept is not None and kept.version == MINOR and set(kept.files) == {linux}, \
                kept and kept.files
            assert kept.relay["vouch"]["github"] == "attested", kept.relay
            assert any(f"{linux} is kept for other cluster nodes" in line for line in a.lines)
            st, body, ok = signed_get(a, "/api/cluster/update")
            offer = json.loads(body)
            assert st == 200 and ok and offer["version"] == MINOR and offer["files"] == [linux]
            assert base64.b64decode(offer["manifest"]) == every[MANIFEST]

            # B, without GitHub, finds it through `peer relay-a`: the vouch makes it available
            result = b.run(b.updates.check())
            assert result["state"] == "available" and result["source"] == {
                "kind": "peer", "where": "relay-a"}, result
            assert result["verification"]["relay"] == "vouched" and \
                result["verification"]["github"] == "unreachable", result
            b.settle()
            staged = stage.read_staged(b.state.data_dir)
            assert staged is not None and staged["version"] == MINOR, b.lines[-5:]
            assert staged["source"] == {"kind": "peer", "where": "relay-a"}
            assert staged["state"] == "available" and staged["verification"]["relay"] == \
                "vouched", staged
            assert staged["asset"]["name"] == linux
            with open(stage.staged_file(b.state.data_dir, staged), "rb") as fh:
                assert fh.read() == every[linux]
            stage.verify_staged(b.state.data_dir, staged)
            assert b.updates.status()["install"]["staged"]["source"] == "peer"
            assert any(f"sending {linux} of ser2netweb {MINOR}" in line for line in a.lines)
            # ... by its id too, or the start of it that Settings -> LAN cluster shows
            for node in (A_ID, A_ID[:relay.ID_SHOWN]):
                b.state.config.updates.sources = [UpdateSource("peer", node=node)]
                assert b.run(b.updates.check())["state"] == "available", node
            for node in (A_ID[:relay.ID_SHOWN - 1], "plant-b", "nobody"):
                b.state.config.updates.sources = [UpdateSource("peer", node=node)]
                result = b.run(b.updates.check())
                assert result["state"] == "failed" and "no cluster node with the ID or name" \
                    in result["sources"][0]["error"], (node, result)
            b.state.config.updates.sources = [UpdateSource("peer", node="relay-a")]

            # B needs a file A does not keep (yet): its check says so and comes again soon;
            # asking made A look at its peers again, so the file is there by then
            win = n["windows-x64"]
            b.updates.asset_key = lambda: "windows-x64"
            stage.remove_staged(b.state.data_dir)
            b.run(b.updates.refresh(force=True))   # (what is staged, read again)
            a.updates._relay_at = None   # (A's last look: longer ago than RELAY_ASKED_S)
            a.state.cluster.forget()     # (... and B's answer before it)
            result = b.run(b.updates.check())
            assert "asset-missing" in [p["code"] for p in result["problems"]], result
            assert b.updates.next_at < time.time() + service.PEER_RETRY_S + 5
            a.settle()
            assert set(relay.kept(a.state.data_dir).files) == {linux, win}
            b.settle()
            if stage.read_staged(b.state.data_dir) is None:   # (it asked before A had it)
                result = b.run(b.updates.check())
                assert result["problems"] == [] or [p["code"] for p in result["problems"]] \
                    == ["peer-vouched"], result
                b.settle()
            assert stage.read_staged(b.state.data_dir) is not None, b.lines[-12:]
            assert stage.read_staged(b.state.data_dir)["asset"]["name"] == win
            b.updates.asset_key = lambda: "linux-x64"

            # a file changed on the relay is refused: nothing is staged
            stage.remove_staged(b.state.data_dir)
            relayed = os.path.join(relay.relay_dir(a.state.data_dir, MINOR), linux)
            with open(relayed, "r+b") as fh:
                fh.write(b"tampered")
            try:
                b.run(b.updates._stage(MINOR))
            except stage.StageError as e:
                assert e.code == "io" and "SHA-256" in str(e), e
            else:
                raise AssertionError("a changed file was staged")
            folder = install.staged_dir(b.state.data_dir, MINOR)
            assert stage.read_staged(b.state.data_dir) is None and not [
                f for f in os.listdir(folder) if f.startswith(linux)], os.listdir(folder)
            with open(relayed, "r+b") as fh:
                fh.write(every[linux][:8])

            # GitHub reachable for B: its manifest is compared, the relay's file taken
            b.updates.api = b.updates.site = gh.url
            n_asked = len(gh.requests)
            staged = b.run(b.updates._stage(MINOR))
            assert staged["verification"]["github"] == "match" and \
                staged["source"]["kind"] == "peer", staged
            files = [p for _m, p, _h in gh.requests[n_asked:] if "/files/" in p]
            assert files == [f"/files/v{MINOR}/{MANIFEST}"], "only the manifest from GitHub"
            b.updates.api = b.updates.site = dead_url()
            # a relay that did not compare the release with GitHub, and B can't: staged as
            # unverified (installed only with an admin's approval)
            rj = os.path.join(relay.relay_dir(a.state.data_dir, MINOR), "relay.json")
            vouched = install.read_json(rj)
            install.write_json(rj, {**vouched, "vouch": {"github": "", "at": 1700000000}})
            staged = b.run(b.updates._stage(MINOR))
            assert staged["state"] == "unverified" and staged["verification"]["relay"] == \
                "none" and staged["approved_by"] == "", staged
            install.write_json(rj, vouched)

            # what the routes refuse
            path = f"/api/cluster/update/file/{MINOR}/{linux}"
            st, body, _ok = signed_get(a, path)
            assert st == 200 and body == every[linux]
            for bad in (f"/api/cluster/update/file/{MINOR}/evil.exe",
                        f"/api/cluster/update/file/{MINOR}/{n['sdist']}",
                        f"/api/cluster/update/file/{MINOR}/relay.json",
                        f"/api/cluster/update/file/{MINOR}/{MANIFEST}",
                        f"/api/cluster/update/file/{PATCH}/{linux}",
                        f"/api/cluster/update/file/latest/{linux}"):
                st, body, ok = signed_get(a, bad)
                assert st == 404 and ok and json.loads(body) == {"error": "not_found"}, \
                    (bad, st, body[:200])
            # (a path the router does not give the handler: not found, or a redirect)
            for bad in (f"/api/cluster/update/file/{MINOR}/..%2Frelay.json",
                        f"/api/cluster/update/file/{MINOR}/{linux}%2F",
                        f"/api/cluster/update/file/{MINOR}/x/{linux}",
                        f"/api/cluster/update/file/{linux}"):
                st, body, _ok = signed_get(a, bad)
                assert st in (404, 307) and every[linux] not in body, (bad, st, body[:200])
            browser = Browser(a.url)
            browser.login("admin", PW)
            for p in ("/api/cluster/update", path):
                for headers, why in (({}, "nothing"), ({KEY_HEADER: "not-the-key"}, "a key"),
                                     ({"Authorization": f"Bearer {TOKEN}"}, "a token")):
                    st, body, _ok = plain_get(a, p, headers)
                    assert st == 403 and b"forbidden" in body, (p, why, st, body[:200])
                st, body, _ok = signed_get(a, p, key="another-cluster-key")
                assert st == 403 and every[linux] not in body, (p, st)
                st, _h, body = browser.get(p, raw=True)
                assert st == 403 and every[linux] not in body, (p, "a session", st)
                st, body, _ok = signed_get(a, p, to=B_ID)
                assert st == 403, (p, "for another node", st)
            refused = [line for line in a.lines if "cluster: refused GET /api/cluster/update" in line]
            assert refused, a.lines[-10:]

            # B's own routes say nothing: it relays nothing (its source is a node)
            st, body, ok = signed_get(b, "/api/cluster/update", to=B_ID)
            assert st == 200 and json.loads(body)["version"] == "", body

            # A in the mode notify: nothing is relayed or sent any more, and what was goes
            a.state.config.updates.mode = "notify"
            st, body, _ok = signed_get(a, path)
            assert st == 404
            st, body, _ok = signed_get(a, "/api/cluster/update")
            assert json.loads(body) == relay.nothing()
            a.run(_call(lambda: a.updates._relay_found(0.0)))   # (as a settings save does)
            a.settle()
            assert not os.listdir(relay.relay_root(a.state.data_dir))
            result = b.run(b.updates.check())
            assert result["state"] == "failed" and [
                p["code"] for p in result["problems"]] == ["peer-nothing"], result
            assert b.updates.next_at < time.time() + service.PEER_RETRY_S + 5, \
                "a check that waits for a node comes again soon"
        finally:
            for node in (b, a):
                if node is not None:
                    node.close()
    print("two nodes: A relays B's file; B without GitHub finds the release through peer A "
          "(name or id), stages it with the vouch; with GitHub its manifest compared; a file "
          "changed on the relay refused; the routes only for a signed request of this "
          "cluster (not without, another key, a session, a token, for another node), only "
          "the relayed version's listed files; the mode notify ends the relay  OK")


async def _call(fn):
    fn()


def test_no_raw_key():
    """A node that only takes the raw key (a release up to 2.8.0, or someone pretending to
    be one) is never sent it for a release, and its answer is not taken."""
    requests = []

    class Legacy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get(KEY_HEADER), self.headers.get(AUTH_HEADER)))
            if self.headers.get(KEY_HEADER) is None:
                body, status = b'{"error": "forbidden"}', 403
            elif self.path.startswith("/api/cluster/local"):
                body, status = json.dumps({"id": "legacy01", "name": "legacy",
                                           "mappings": []}).encode(), 200
            else:
                body, status = json.dumps(offer_of(MINOR)).encode(), 200   # (not base64)
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Legacy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    node = None
    try:
        node = Node(B_ID, "plant-b", [f"127.0.0.1:{srv.server_address[1]}"],
                    {"mode": "notify", "sources": [{"kind": "peer", "node": "legacy01"}]})
        node.updates.api = node.updates.site = dead_url()
        assert node.state.config.cluster.legacy_auth, "(the default: the raw key for old nodes)"
        result = node.run(node.updates.check())
        assert result["state"] == "failed" and "no signed answer" in \
            result["sources"][0]["error"], result
        keyed = [p for p, key, _a in requests if key is not None]
        assert keyed and all(p.startswith("/api/cluster/local") for p in keyed), requests
        assert not any(p.startswith("/api/cluster/update") for p, _k, _a in requests), \
            "nothing asked of it about a release"
    finally:
        if node is not None:
            node.close()
        srv.shutdown()
        srv.server_close()
    print("a node that only takes the raw key is never sent it for a release  OK")


# ---------------------------------------------------------------------------- the page
def test_linux_note():
    # (off Linux, linux.py can't be imported: a stand-in module with what the page asks)
    stand_in = None
    try:
        from ser2netweb.updates.install import linux
    except ImportError:
        name = "ser2netweb.updates.install.linux"
        linux = stand_in = sys.modules[name] = types.ModuleType(name)
        setattr(sys.modules["ser2netweb.updates.install"], "linux", stand_in)

    csrf = "relay-test-csrf"
    config = {"users": [{"username": "admin", "password_hash": hash_password(PW), "role": "admin",
                         "pwd_version": 1}],
              "updates": {"mode": "download", "sources": [
                  {"kind": "peer", "node": "relay-a"}, {"kind": "github"}]}}
    kept = getattr(linux, "trusted_sources", None)
    linux.trusted_sources = lambda: [{"kind": "github"}]
    try:
        with installer(Fake(kind=install.LINUX_SYSTEMD, restarts=True)), App(config) as a:
            st, h, _ = a.call("POST", "/login", fields={"username": "admin", "password": PW,
                                                        "_csrf": csrf},
                              headers={"Cookie": f"ser2net_csrf={csrf}"})
            assert st == 303, st
            session = f"ser2net_csrf={csrf}; ser2net_session={cookies(h)['ser2net_session'][0]}"
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": session})
            assert st == 200
            note = page.split('id="update-peer-untrusted"', 1)[1].split("</div>", 1)[0]
            assert "The installer trusts no cluster node: a release from peer relay-a is " \
                   "downloaded and shown here" in note, note
            st, _h, page = a.call("GET", "/settings",
                                  headers={"Cookie": session + "; ser2net_lang=tr"})
            assert "Kurulum programı hiçbir küme düğümüne güvenmez: peer relay-a kaynağından" \
                in page, "in Turkish too"
            a.loop.run_until_complete(a.state.updates.stop())
        with installer(Fake(kind=install.PIP)), App(config) as a:
            st, h, _ = a.call("POST", "/login", fields={"username": "admin", "password": PW,
                                                        "_csrf": csrf},
                              headers={"Cookie": f"ser2net_csrf={csrf}"})
            session = f"ser2net_csrf={csrf}; ser2net_session={cookies(h)['ser2net_session'][0]}"
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": session})
            assert st == 200 and 'id="update-peer-untrusted"' not in page, \
                "only where root's installer decides"
            a.loop.run_until_complete(a.state.updates.stop())
    finally:
        if kept is not None:
            linux.trusted_sources = kept
        else:
            del linux.trusted_sources
        if stand_in is not None:
            del sys.modules["ser2netweb.updates.install.linux"]
            delattr(sys.modules["ser2netweb.updates.install"], "linux")
    print("Settings -> Updates of the Linux binary under systemd: root's installer trusts no "
          "cluster node, said  OK")


if __name__ == "__main__":
    test_keep()
    test_keep_github()
    test_wanted()
    test_peer_source()
    test_two_nodes()
    test_no_raw_key()
    test_linux_note()
    print("\nPASS: the cluster relay of updates")
