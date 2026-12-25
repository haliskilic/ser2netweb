"""The cluster relay's edges (ser2netweb/updates/relay.py): what it keeps and serves when its
folder is damaged or changes under it, and how a node whose source is `peer <node>` finds
the node and takes a file from it (relay.Peers, against a stand-in cluster on an event loop
of its own; the two-node tests are in test_update_relay.py).

  * relay_dir() takes a release X.Y.Z only; drop() of anything else changes nothing;
  * kept() leaves out a version whose manifest is a folder (no file descriptor left open
    by it) or larger than the limit, can't be read, is another version's, or disagrees with
    SHA256SUMS - and then serves the older version that is right;
  * open_file(): a file that can't be opened, or that changed after it was checked (another
    size, gone, a folder in its place: nothing left open), is not served; chunks() stops at
    the file's end and closes it;
  * keep(): a link in place of the version's folder is replaced by a folder (its target
    untouched); a file that does not fit on the disk (its margin) is said and left out,
    one whose free space can't be read is kept;
  * Peers: the LAN cluster off; a node found by its id, the start of its id or its name
    (case aside) - two that answer to it, none; no signed answer about the release; a
    node that never answers (no answer in time); a download that is refused (404, no
    answer), shorter or longer than the manifest says, of another hash: no file, no
    .part; a good one, with its progress.

Run: python3 tests/updates/test_update_relay_edges.py
"""
import asyncio
import contextlib
import io
import os
import shutil
import sys
import tempfile
import threading
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._fake_github import release_files

from ser2netweb import __version__
from ser2netweb.config import UpdateSource
from ser2netweb.updates import MANIFEST, SUMS, relay, stage
from ser2netweb.updates.check import Cache, Found
from ser2netweb.updates.manifest import MANIFEST_MAX_BYTES, parse, parse_sums
from ser2netweb.updates.net import FetchError
from ser2netweb.updates.version import parse as parse_v

V = parse_v(__version__)
MINOR = f"{V.major}.{V.minor + 1}.0"
MAJOR = f"{V.major + 1}.0.0"


def write_release(folder, version, size=2048):
    files, manifest, sums = release_files(version, size)
    os.makedirs(folder, exist_ok=True)
    for name, data in {**files, MANIFEST: manifest, SUMS: sums}.items():
        with open(os.path.join(folder, name), "wb") as fh:
            fh.write(data)
    return files, manifest, sums


def found_of(manifest, sums):
    return Found(parse(manifest), parse_sums(sums), raw_manifest=manifest, raw_sums=sums)


def relayed(tmp, version=MINOR, keys=("linux-x64", "windows-x64")):
    """A data folder that relays `version` (from a folder source) with the files of `keys`."""
    share = os.path.join(tmp, "share-" + version)
    files, manifest, sums = write_release(share, version)
    data = os.path.join(tmp, "data")
    os.makedirs(data, exist_ok=True)
    relay.keep(data, UpdateSource("folder", path=share), found_of(manifest, sums),
               {"github": "match"}, list(keys), Cache())
    return data, files, manifest, sums


@contextlib.contextmanager
def patched(obj, name, value):
    kept = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, kept)


def _linux_x64(files):
    return next(n for n in files if n.endswith("linux-x64"))


# ---------------------------------------------------------------------------- the folder
def test_names():
    with tempfile.TemporaryDirectory() as tmp:
        for bad in ("latest", "v" + MINOR, "3.3", "03.3.0", "3.3.0-rc.1", "../3.3.0", 5, None):
            try:
                relay.relay_dir(tmp, bad)
            except ValueError as e:
                assert "is not a release version X.Y.Z" in str(e)
            else:
                raise AssertionError(bad)
        data, _files, _m, _s = relayed(tmp)
        for bad in ("latest", "..", ""):
            relay.drop(data, bad)
        assert relay.kept(data).version == MINOR, "drop() of no version changes nothing"
    print("relay_dir: a release X.Y.Z only; drop() of anything else changes nothing  OK")


def open_fds():
    """How many file descriptors this process has open (None where that can't be told)."""
    for d in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(d):
            return len(os.listdir(d))
    return None


def test_kept_skips_damage():
    with tempfile.TemporaryDirectory() as tmp:
        data, files, manifest, sums = relayed(tmp)
        folder = relay.relay_dir(data, MINOR)
        assert relay.kept(data).version == MINOR
        _f2, manifest2, sums2 = release_files(MAJOR)
        newer = relay.relay_dir(data, MAJOR)

        def newest_is(setup):
            """MAJOR beside MINOR, set up by `setup`: left out, MINOR served instead."""
            shutil.rmtree(newer, ignore_errors=True)
            shutil.copytree(folder, newer)
            rj = os.path.join(newer, relay.RELAY_FILE)
            relay.write_json(rj, {**relay.read_json(rj), "version": MAJOR})
            setup()
            k = relay.kept(data)
            assert k is not None and k.version == MINOR, setup.__doc__
            assert relay.offer(data)["version"] == MINOR

        def another_version():
            """the manifest of another version"""   # (MINOR's in MAJOR's folder)
        newest_is(another_version)

        def directory():
            """a folder in the manifest's place"""
            os.remove(os.path.join(newer, MANIFEST))
            os.makedirs(os.path.join(newer, MANIFEST))
        newest_is(directory)
        # ... asked again and again (each signed peer's GET /api/cluster/update): no file
        # descriptor left open by it (before 3.7.2 one per call)
        before = open_fds()
        for _ in range(10):
            assert relay.kept(data).version == MINOR
        assert before is None or open_fds() == before, (before, open_fds())

        def too_large():
            """a manifest larger than the limit"""
            with open(os.path.join(newer, MANIFEST), "wb") as fh:
                fh.write(b" " * (MANIFEST_MAX_BYTES + 1))
        newest_is(too_large)

        def unreadable():
            """a manifest that is no manifest"""
            with open(os.path.join(newer, MANIFEST), "wb") as fh:
                fh.write(b"{}")
        newest_is(unreadable)

        def disagree():
            """MAJOR's manifest with SHA256SUMS of other files"""
            with open(os.path.join(newer, MANIFEST), "wb") as fh:
                fh.write(manifest2)
            with open(os.path.join(newer, SUMS), "wb") as fh:
                fh.write(release_files(MAJOR, 1024)[2])
        newest_is(disagree)

        def no_sums():
            """no SHA256SUMS"""
            os.remove(os.path.join(newer, SUMS))
        newest_is(no_sums)

        # MAJOR right: it is the one served
        with open(os.path.join(newer, MANIFEST), "wb") as fh:
            fh.write(manifest2)
        with open(os.path.join(newer, SUMS), "wb") as fh:
            fh.write(sums2)
        k = relay.kept(data)
        assert k.version == MAJOR and relay.offer(data)["version"] == MAJOR
    print("kept(): a newer version whose manifest is a folder, too large, no manifest, another "
          "version's, disagrees with SHA256SUMS or has none is left out; the older one served  OK")


def test_open_file_changed():
    with tempfile.TemporaryDirectory() as tmp:
        data, files, _manifest, _sums = relayed(tmp)
        name = _linux_x64(files)
        path = os.path.join(relay.relay_dir(data, MINOR), name)
        k = relay.kept(data)
        assert name in k.files
        got = relay.open_file(data, MINOR, name)
        assert got is not None and got[1] == len(files[name])
        got[0].close()
        # changed after kept() looked: another size, a folder in its place
        with patched(relay, "kept", lambda _data: k):
            with open(path, "ab") as fh:
                fh.write(b"!")
            assert relay.open_file(data, MINOR, name) is None, "another size"
            os.remove(path)
            assert relay.open_file(data, MINOR, name) is None, "gone"
            # a folder in its place: not served, nothing left open (before 3.7.2: an error,
            # a 500 for the peer, and a file descriptor left open)
            os.makedirs(path)
            before = open_fds()
            assert relay.open_file(data, MINOR, name) is None, "a folder"
            assert before is None or open_fds() == before, (before, open_fds())
            os.rmdir(path)
        with open(path, "wb") as fh:
            fh.write(files[name])
        if os.name == "posix" and os.geteuid() != 0:
            os.chmod(path, 0)
            try:
                assert relay.open_file(data, MINOR, name) is None, "can't be opened"
            finally:
                os.chmod(path, 0o600)
        else:
            print("SKIP a relayed file that can't be opened: needs POSIX permissions and a user "
                  "other than root")
        fh, size = relay.open_file(data, MINOR, name)
        assert b"".join(relay.chunks(fh, size)) == files[name] and fh.closed
    short = io.BytesIO(b"abc")
    assert list(relay.chunks(short, 10)) == [b"abc"] and short.closed, "its end comes first"
    long = io.BytesIO(b"abcdef")
    assert b"".join(relay.chunks(long, 4)) == b"abcd" and long.closed, "at most `size` bytes"
    print("open_file(): a file changed after the check (another size, gone) or that can't be "
          "opened is not served; chunks() stops at the end or the size and closes  OK")


def test_keep_link_and_space():
    with tempfile.TemporaryDirectory() as tmp:
        share = os.path.join(tmp, "share")
        files, manifest, sums = write_release(share, MINOR)
        found = found_of(manifest, sums)
        data = os.path.join(tmp, "data")
        os.makedirs(relay.relay_root(data))
        elsewhere = os.path.join(tmp, "elsewhere")
        os.makedirs(elsewhere)
        with open(os.path.join(elsewhere, "keep.txt"), "w") as fh:
            fh.write("x")
        folder = relay.relay_dir(data, MINOR)
        try:
            os.symlink(elsewhere, folder, target_is_directory=True)
        except (OSError, NotImplementedError) as e:
            print(f"SKIP a link in place of the relay's folder: no symbolic link here ({e})")
        else:
            relay.keep(data, UpdateSource("folder", path=share), found, {}, ["linux-x64"],
                       Cache())
            assert not os.path.islink(folder) and os.path.isdir(folder)
            assert os.listdir(elsewhere) == ["keep.txt"], "the link's target is untouched"
            assert relay.kept(data).version == MINOR
            shutil.rmtree(folder)
        said = []
        name = _linux_x64(files)
        with patched(stage, "_free", lambda _folder: len(files[name]) + stage.SPACE_MARGIN - 1):
            kept = relay.keep(data, UpdateSource("folder", path=share), found, {}, ["linux-x64"],
                              Cache(), say=said.append)
        assert kept["files"] == {} and said == [f"{name} is not relayed: too little free disk "
                                                "space"], said
        assert not os.path.exists(os.path.join(folder, name))
        with patched(stage, "_free", lambda _folder: None):   # (can't be read: tried)
            kept = relay.keep(data, UpdateSource("folder", path=share), found, {},
                              ["linux-x64"], Cache())
        assert set(kept["files"]) == {name}
    print("keep(): a link in place of its folder replaced by a folder; a file that leaves too "
          "little disk space said and left out; free space unknown: kept  OK")


def test_keep_stops():
    """A stop of ser2netweb ends a pass at once: between two files, and in one."""
    with tempfile.TemporaryDirectory() as tmp:
        share = os.path.join(tmp, "share")
        _files, manifest, sums = write_release(share, MINOR, size=3 << 20)
        found = found_of(manifest, sums)
        for after in (0, 1, 2):   # (asked before a file, after its first pieces)
            data = os.path.join(tmp, f"data{after}")
            asked = []

            def stop(asked=asked, after=after):
                asked.append(1)
                return len(asked) > after
            try:
                relay.keep(data, UpdateSource("folder", path=share), found, {},
                           ["linux-x64", "windows-x64"], Cache(), stop=stop)
            except relay.Stopped:
                pass
            else:
                raise AssertionError("it went on")
            assert len(asked) == after + 1, asked
            assert os.listdir(relay.relay_dir(data, MINOR)) == [], "nothing half-fetched stays"
    print("keep(): a stop ends it before the next file and within one  OK")


# ---------------------------------------------------------------------------- Peers
class Cluster:
    """ClusterDiscovery as relay.Peers uses it: nodes [(target, /api/cluster/local answer)],
    `offer` what GET /api/cluster/update answers, `body`/`status` the file download's."""

    def __init__(self, nodes, active=True):
        self.cluster = types.SimpleNamespace(active=active)
        self.nodes = nodes
        self.offer = None
        self.body, self.status = b"", 200
        self.hang = False
        self.got = []

    def all_targets(self):
        return [t for t, _d in self.nodes]

    async def fetch_peer(self, target, timeout=2.5):
        if self.hang:
            await asyncio.Event().wait()
        answer = next(d for t, d in self.nodes if t is target)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def get_peer(self, target, path, timeout=3.0, *, signed=False):
        assert signed, "a release is asked about signed only"
        self.got.append((target["ip"], path))
        return self.offer

    async def download_peer(self, target, path, write, limit, timeout=15.0):
        self.got.append((target["ip"], path))
        for i in range(0, len(self.body), 1000):
            write(self.body[i:i + 1000])
        return self.status


@contextlib.contextmanager
def loop_thread():
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    try:
        yield loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(10)
        loop.close()


def _target(ip, nid="", name=""):
    t = {"ip": ip, "port": 8080}
    if nid:
        t["id"] = nid
    if name:
        t["name"] = name
    return t


def peer_error(fn) -> str:
    try:
        fn()
    except FetchError as e:
        return str(e)
    raise AssertionError("no FetchError")


def test_peers_find():
    a, b, c, d = (_target("10.0.0.2"), _target("10.0.0.3"), _target("10.0.0.4", nid="cafe0123beef0004"),
                  _target("10.0.0.5"))
    nodes = [(a, {"id": "aaaa1111bbbb0002", "name": "Line-7"}),
             (b, {"id": "aaaa1111cccc0003", "name": "line-8"}),
             (c, OSError("gone")),
             (d, {"id": "dddd0000eeee0005", "name": "LINE-8"})]
    cluster = Cluster(nodes)
    cluster.offer = {"version": ""}
    with loop_thread() as loop:
        peers = relay.Peers(cluster, loop, timeout=0.5)
        for node, ip in (("aaaa1111bbbb0002", "10.0.0.2"), ("aaaa1111c", "10.0.0.3"),
                         ("line-7", "10.0.0.2"), ("cafe0123beef0004", "10.0.0.4"),
                         ("cafe0123", "10.0.0.4"), ("dddd0000", "10.0.0.5")):
            assert peers.info(node)["version"] == "", node
            assert cluster.got[-1] == (ip, relay.OFFER_PATH), (node, cluster.got[-1])
        for node, words in (("aaaa1111", "several cluster nodes answer to aaaa1111"),
                            ("Line-8", "several cluster nodes answer to Line-8"),
                            ("aaaa111", "no cluster node with the ID or name aaaa111"),
                            ("line-9", "no cluster node with the ID or name line-9")):
            assert words in peer_error(lambda node=node: peers.info(node)), node
        cluster.offer = None
        assert "no signed answer about its release" in peer_error(lambda: peers.info("line-7"))
        cluster.cluster.active = False
        assert "the LAN cluster is off" in peer_error(lambda: peers.info("line-7"))
        cluster.cluster.active = True
        cluster.hang = True
        quick = relay.Peers(cluster, loop, timeout=0.1)
        assert peer_error(lambda: quick.info("line-7")) == "no answer in time"
        cluster.hang = False
        cluster.offer = {"version": "x"}
        assert "names no release version" in peer_error(lambda: peers.info("line-7"))
    print("Peers: found by id, the start of an id (8+), a name in any case; two that answer "
          "to it, none, no signed answer, the cluster off, a node that never answers  OK")


def test_own_timeout():
    """A TimeoutError of the coroutine's own (the data folder on a network file system:
    ETIMEDOUT) ends the call; since Python 3.11 it is the class the wait itself raises."""
    async def fails():
        raise TimeoutError(110, "Connection timed out")
    got = []
    with loop_thread() as loop:
        peers = relay.Peers(Cluster([]), loop)

        def call():
            try:
                got.append(peers._call(fails(), None))
            except Exception as e:
                got.append(e)
        t = threading.Thread(target=call, daemon=True)
        t.start()
        t.join(10)
        assert got, "still waiting for a call that has ended"
        assert isinstance(got[0], TimeoutError) and got[0].errno == 110, repr(got[0])
    print("Peers: a download that fails with a TimeoutError of its own ends  OK")


def test_peers_download():
    files, manifest, _sums = release_files(MINOR)
    asset = parse(manifest).asset("linux-x64")
    body = files[asset.name]
    cluster = Cluster([(_target("10.0.0.2"), {"id": "aaaa1111bbbb0002", "name": "a"})])
    with loop_thread() as loop, tempfile.TemporaryDirectory() as tmp:
        peers = relay.Peers(cluster, loop)
        dest = os.path.join(tmp, asset.name)

        def refused(want):
            e = peer_error(lambda: peers.download("a", MINOR, asset, dest))
            assert want in e, (want, e)
            assert not os.path.exists(dest) and not os.path.exists(dest + ".part")
        cluster.body, cluster.status = b"", 404
        refused("HTTP 404")
        cluster.status = 0
        refused("no answer")
        cluster.body, cluster.status = body[:-10], 200
        refused(f"{len(body) - 10} bytes, the manifest says {len(body)}")
        cluster.body = body[::-1]
        refused("SHA-256 ")
        cluster.body = body + b"!"
        try:
            peers.download("a", MINOR, asset, dest)
        except OSError as e:
            assert f"larger than the {len(body)} bytes the manifest says" in str(e), e
        else:
            raise AssertionError("more bytes than the manifest says")
        assert not os.path.exists(dest) and not os.path.exists(dest + ".part")
        with open(dest + ".part", "wb") as fh:
            fh.write(b"left over")
        cluster.body, seen = body, []
        peers.download("a", MINOR, asset, dest, progress=seen.append)
        with open(dest, "rb") as fh:
            assert fh.read() == body
        assert seen[-1] == len(body) and not os.path.exists(dest + ".part")
        assert cluster.got[-1] == ("10.0.0.2", f"{relay.FILE_PATH}/{MINOR}/{asset.name}")
    print("Peers.download: refused (404, no answer), shorter, another hash, longer: no file, no "
          ".part; a good one with its progress, a .part left over replaced  OK")


def main():
    test_names()
    test_kept_skips_damage()
    test_open_file_changed()
    test_keep_link_and_space()
    test_keep_stops()
    test_peers_find()
    test_own_timeout()
    test_peers_download()
    print("\nPASS: the cluster relay's edges")


if __name__ == "__main__":
    main()
