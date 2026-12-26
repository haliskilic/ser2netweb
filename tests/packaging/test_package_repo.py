"""The APT and DNF / zypper repositories on GitHub Pages: tools/release/package_repo.py and
.github/workflows/package-repo.yml, without the network, gpg or a package manager.

* which releases the repositories hold: the newest three published ones with packages, by
  version (no drafts, pre-releases or other tags), or up to a given tag; each file checked
  against its release's SHA256SUMS and the digest GitHub lists;
* the files users get: ser2netweb.sources (deb822, Signed-By the dearmored keyring in
  /usr/share/keyrings), ser2netweb.repo (repo_gpgcheck=1 and gpgcheck=1, with the reason);
  the committed key packaging/linux/ser2netweb-archive-keyring.asc is the documented one (its
  fingerprint and expiry, read from its packets);
* the commands: docs/PACKAGES.md and its Turkish twin, both READMEs (each linking the page in
  its language) and the instructions page packages/index.html
  give the tool's commands (the ones tests/package_repo_smoke.sh runs in containers), with
  the fingerprint; the page links the files at the site's root, where they stay;
* `verify` finds a Packages, Release, repomd.xml or primary that doesn't match its files
  (on small trees made here), reads InRelease's signed text and an armored key, and takes
  an .rpm only with a good signature by the site's key (rpmkeys -Kv as rpm 4 and rpm 6
  write it; an unsigned one passes rpm -K on its digests alone);
* `sign` signs every .rpm with rpmsign, the key's passphrase in a file of gpg's home (0600,
  removed afterwards; never an argument), then makes each architecture's repodata again;
* the workflow: its triggers, least privilege per job, the signing secrets in the signing
  step only and only for a release's run or one on main or a v* tag (never a pull
  request's or another branch's), the deployment only after the container tests and never
  from a pull request; release.yml starts it once a release is out.

Run: python3 tests/packaging/test_package_repo.py   (stdlib only)
"""
import base64
import datetime
import gzip
import hashlib
import inspect
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._workflows import ROOT, jobs, key, needs, permissions, read, steps

sys.path.insert(0, os.path.join(ROOT, "tools", "release"))

import package_repo as pr


def text(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def raises(fn, *args, **kwargs) -> str:
    try:
        fn(*args, **kwargs)
    except SystemExit as e:
        return str(e)
    raise AssertionError(f"{fn.__name__}{args} didn't fail")


def release(tag, *, draft=False, prerelease=False, packages=True, version=None):
    v = version or tag.removeprefix("v")
    names = [f"ser2netweb_{v}_amd64.deb", f"ser2netweb_{v}_arm64.deb",
             f"ser2netweb-{v}-1.x86_64.rpm", f"ser2netweb-{v}-1.aarch64.rpm"] if packages else []
    assets = [{"name": n, "browser_download_url": f"https://example.invalid/{n}"}
              for n in [*names, "SHA256SUMS", "ser2netweb-linux-x64"]]
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease, "assets": assets}


def test_select():
    releases = [release("v3.0.1"), release("v3.1.0-rc.1", prerelease=True), release("v2.9.0",
                packages=False), release("v3.2.0", draft=True), release("v3.0.0"),
                release("v3.1.0"), release("v3.0.2"), release("nightly"),
                release("v3.0.3", version="3.0.2")]  # (its files are another version's)
    got = [r["tag_name"] for r in pr.select(releases)]
    assert got == ["v3.1.0", "v3.0.2", "v3.0.1"], got
    assert [r["tag_name"] for r in pr.select(releases, "v3.0.1")] == ["v3.0.1", "v3.0.0"]
    assert [r["tag_name"] for r in pr.select(releases, keep=1)] == ["v3.1.0"]
    for tag in ("v3.1.0-rc.1", "v2.9.0", "v3.2.0", "v9.9.9", "v3.0.3"):
        assert "is not a published release" in raises(pr.select, releases, tag), tag
    assert "no published release has packages" in raises(pr.select, [release("v2.9.0",
                                                                             packages=False)])
    names = [a["name"] for a in pr.package_assets(release("v3.0.0"))]
    assert sorted(names) == ["ser2netweb-3.0.0-1.aarch64.rpm", "ser2netweb-3.0.0-1.x86_64.rpm",
                             "ser2netweb_3.0.0_amd64.deb", "ser2netweb_3.0.0_arm64.deb"], names
    print("the newest three published releases with packages, by version (or up to a tag)  OK")


def test_checksums():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "ser2netweb_3.0.0_amd64.deb")
        with open(path, "wb") as fh:
            fh.write(b"a package")
        digest = hashlib.sha256(b"a package").hexdigest()
        sums = pr.read_sums(f"{digest}  ser2netweb_3.0.0_amd64.deb\n{'0' * 64} *other.rpm\n"
                            "not a line\n")
        assert sums == {"ser2netweb_3.0.0_amd64.deb": digest, "other.rpm": "0" * 64}, sums
        assert pr.check_file(path, sums, f"sha256:{digest}") == digest
        assert "GitHub lists" in raises(pr.check_file, path, sums, "sha256:" + "1" * 64)
        assert "SHA256SUMS says" in raises(pr.check_file, path,
                                           {"ser2netweb_3.0.0_amd64.deb": "2" * 64})
        assert "not in its release's SHA256SUMS" in raises(pr.check_file, path, {})
    print("every file is checked against SHA256SUMS and GitHub's digest  OK")


def _expiry(data: bytes) -> datetime.date:
    """The primary key's expiry: its creation time plus the key expiration time of its
    self-signature (RFC 4880 5.2.3.6)."""
    pkts = pr.packets(data)
    created = int.from_bytes(pkts[0][1][1:5], "big")
    for tag, body in pkts:
        if tag == 2 and body[0] == 4 and body[1] == 0x13:
            hashed = body[6:6 + int.from_bytes(body[4:6], "big")]
            i = 0
            while i < len(hashed):
                n = hashed[i]
                if n < 192:
                    size, i = n, i + 1
                elif n < 255:
                    size, i = ((n - 192) << 8) + hashed[i + 1] + 192, i + 2
                else:
                    size, i = int.from_bytes(hashed[i + 1:i + 5], "big"), i + 5
                if hashed[i] & 0x7F == 9:
                    seconds = int.from_bytes(hashed[i + 1:i + 5], "big")
                    when = datetime.datetime.fromtimestamp(created + seconds, datetime.timezone.utc)
                    return when.date()
                i += size
    raise AssertionError("the key doesn't expire")


def test_committed_key():
    asc = text(os.path.join("packaging", "linux", "ser2netweb-archive-keyring.asc"))
    assert asc.startswith("-----BEGIN PGP PUBLIC KEY BLOCK-----\n"), "a public key"
    assert "PRIVATE" not in asc
    data = pr.dearmor(asc)
    assert pr.fingerprints(data) == [pr.FINGERPRINT], pr.fingerprints(data)
    tags = [tag for tag, _body in pr.packets(data)]
    assert tags == [6, 13, 2], f"one key, one user ID, its self-signature: {tags}"
    key_body = pr.packets(data)[0][1]
    assert key_body[5] == 1 and int.from_bytes(key_body[6:8], "big") == 4096, "RSA 4096"
    assert str(_expiry(data)) == pr.KEY_EXPIRES, (_expiry(data), pr.KEY_EXPIRES)
    # a damaged armor is refused
    lines = asc.splitlines()
    crc = next(i for i, line in enumerate(lines) if line.startswith("="))
    lines[crc] = "=" + base64.b64encode(b"\0\0\0").decode()
    assert "checksum" in raises(pr.dearmor, "\n".join(lines))
    assert pr.spaced(pr.FINGERPRINT) == "B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799"
    print(f"packaging/linux/{pr.KEYRING}.asc is {pr.FINGERPRINT}, RSA 4096, until {pr.KEY_EXPIRES}  OK")


def test_repository_files():
    sources = pr.SOURCES.format(base=pr.SITE_URL)
    (para,) = pr.deb822(sources)
    assert para == {"Types": "deb", "URIs": f"{pr.SITE_URL}/deb", "Suites": "stable",
                    "Components": "main", "Architectures": "amd64 arm64",
                    "Signed-By": "/usr/share/keyrings/ser2netweb-archive-keyring.gpg"}, para
    repo = pr.REPO_FILE.format(base=pr.SITE_URL)
    lines = repo.splitlines()
    want = {"[ser2netweb]", "name=ser2netweb", f"baseurl={pr.SITE_URL}/rpm/$basearch",
            "type=rpm-md", "enabled=1", "repo_gpgcheck=1", "gpgcheck=1", "pkg_gpgcheck=1",
            f"gpgkey={pr.SITE_URL}/ser2netweb-archive-keyring.asc"}
    assert want == {line for line in lines if not line.startswith("#")}, lines
    reason = repo.split("[ser2netweb]", 1)[1].split("repo_gpgcheck=1", 1)[0]
    assert "SHA-256 of every package" in reason and "and of every package" in reason, reason
    assert "zypper by pkg_gpgcheck" in reason, "zypper skips packages without it"
    print("ser2netweb.sources pins the keyring; ser2netweb.repo checks the signed metadata "
          "and every package's signature  OK")


def _blocks(markdown: str) -> list[list[str]]:
    return [b.strip("\n").splitlines() for b in re.findall(r"```(?:bash|sh)?\n(.*?)```",
                                                          markdown, re.S)]


def test_documented_commands():
    # the page in English and its Turkish twin give the same commands
    for page in (os.path.join("docs", "PACKAGES.md"), os.path.join("docs", "tr", "PACKAGES.md")):
        doc = text(page)
        blocks = _blocks(doc)
        for family in pr.COMMANDS:
            for part in ("install", "update", "remove"):
                want = pr.commands(family, part)
                assert want in blocks, f"{page} has no block of {family} {part}: {want}"
        assert pr.FINGERPRINT in doc and pr.spaced(pr.FINGERPRINT) in doc, page
        assert pr.KEY_EXPIRES in doc, page
    # each README links the page in its own language
    for readme, page in (("README.md", "docs/PACKAGES.md"), ("README.tr.md", "docs/tr/PACKAGES.md")):
        body = text(readme)
        for family in ("apt", "dnf"):
            for line in pr.commands(family):
                assert line in body, f"{readme} doesn't give `{line}`"
        assert pr.spaced(pr.FINGERPRINT) in body, readme
        assert f"]({page}" in body, f"{readme} doesn't link {page}"
    page = pr.index_html([{"version": "3.0.1"}, {"version": "3.0.0"}])
    for family in pr.COMMANDS:
        for part in ("install", "update", "remove"):
            for line in pr.commands(family, part):
                assert line.replace("&", "&amp;") in page, line
    assert pr.spaced(pr.FINGERPRINT) in page and "3.0.1, 3.0.0" in page
    assert "<script" not in page and "http://" not in page, "a static page, https links"
    # packages/index.html: the repository files are one folder up, at the paths they keep
    for name in ("ser2netweb.repo", "ser2netweb.sources", f"{pr.KEYRING}.asc", f"{pr.KEYRING}.gpg"):
        assert f'<a href="../{name}">' in page, name
    assert 'href="ser2netweb' not in page and f'href="{pr.KEYRING}' not in page
    build = inspect.getsource(pr.build)
    assert 'write(os.path.join(site, "packages", "index.html"), index_html(releases))' in build
    assert '"index.html")' not in build.replace('"packages", "index.html")', ""), "no root page"
    batch = pr.commands("zypper", base="http://127.0.0.1:1/good", batch=True, root=True)
    assert batch[1] == "zypper --non-interactive addrepo http://127.0.0.1:1/good/ser2netweb.repo"
    assert pr.commands("apt", batch=True)[-1] == "sudo apt install -y ser2netweb"
    print("docs/PACKAGES.md (+ tr/), both READMEs and packages/index.html give the tested commands  OK")


# --- verify on small trees -------------------------------------------------------------------

def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _put(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def _deb_tree(deb: str) -> None:
    dists = os.path.join(deb, "dists", "stable")
    release = ["Suite: stable", "Components: main", "Architectures: amd64 arm64",
               "Acquire-By-Hash: yes", "SHA256:"]
    for arch in pr.DEB_ARCHES:
        name = f"ser2netweb_3.0.0_{arch}.deb"
        package = f"a {arch} package".encode()
        _put(os.path.join(deb, *pr.POOL.split("/"), name), package)
        stanza = (f"Package: ser2netweb\nArchitecture: {arch}\nVersion: 3.0.0\n"
                  f"Filename: {pr.POOL}/{name}\nSize: {len(package)}\nSHA256: {_sha(package)}\n"
                  "Description: x\n more\n").encode()
        folder = os.path.join(dists, "main", f"binary-{arch}")
        for index, data in (("Packages", stanza), ("Packages.gz", gzip.compress(stanza))):
            _put(os.path.join(folder, index), data)
            _put(os.path.join(folder, "by-hash", "SHA256", _sha(data)), data)
            release.append(f" {_sha(data)} {len(data)} main/binary-{arch}/{index}")
    _put(os.path.join(dists, "Release"), ("\n".join(release) + "\n").encode())


def _rpm_tree(folder: str, version: str = "3.0.0") -> None:
    rpm = b"an rpm"
    name = f"ser2netweb-{version}-1.x86_64.rpm"
    _put(os.path.join(folder, name), rpm)
    primary = gzip.compress(
        f'<metadata xmlns="http://linux.duke.edu/metadata/common" packages="1"><package>'
        f'<checksum type="sha256" pkgid="YES">{_sha(rpm)}</checksum>'
        f'<size package="{len(rpm)}"/><location href="{name}"/>'
        f'</package></metadata>'.encode())
    name = f"repodata/{_sha(primary)}-primary.xml.gz"
    _put(os.path.join(folder, *name.split("/")), primary)
    _put(os.path.join(folder, "repodata", "repomd.xml"),
         f'<repomd xmlns="http://linux.duke.edu/metadata/repo"><data type="primary">'
         f'<checksum type="sha256">{_sha(primary)}</checksum><location href="{name}"/>'
         f'</data></repomd>'.encode())


def test_verify_finds_mismatches():
    with tempfile.TemporaryDirectory() as tmp:
        deb = os.path.join(tmp, "deb")
        _deb_tree(deb)
        assert pr.check_release(deb) == [], pr.check_release(deb)
        packages = os.path.join(deb, "dists", "stable", "main", "binary-arm64", "Packages")
        with open(packages, "rb") as fh:
            data = fh.read()
        _put(packages, data.replace(b"Version: 3.0.0", b"Version: 3.0.1"))
        problems = pr.check_release(deb)
        assert "main/binary-arm64/Packages doesn't match Release" in problems, problems
        assert any("Version 3.0.1" in p for p in problems), problems
        _put(packages, data)
        _put(os.path.join(deb, *pr.POOL.split("/"), "ser2netweb_3.0.0_amd64.deb"), b"changed")
        assert pr.check_release(deb) == [f"{pr.POOL}/ser2netweb_3.0.0_amd64.deb doesn't match "
                                         "binary-amd64/Packages"], pr.check_release(deb)
        _put(os.path.join(deb, *pr.POOL.split("/"), "ser2netweb_3.0.1_amd64.deb"), b"extra")
        assert any("the pool has" in p for p in pr.check_release(deb))

        rpm = os.path.join(tmp, "rpm", "x86_64")
        _rpm_tree(rpm)
        assert pr.check_repodata(rpm) == [], pr.check_repodata(rpm)
        _put(os.path.join(rpm, "ser2netweb-3.0.0-1.x86_64.rpm"), b"another rpm")
        assert pr.check_repodata(rpm) == ["ser2netweb-3.0.0-1.x86_64.rpm doesn't match "
                                          "primary"], pr.check_repodata(rpm)
        repomd = os.path.join(rpm, "repodata", "repomd.xml")
        with open(repomd, encoding="utf-8") as fh:
            body = fh.read()
        _put(repomd, re.sub(r"[0-9a-f]{64}</checksum>", "0" * 64 + "</checksum>",
                            body).encode())
        assert any("doesn't match repomd.xml" in p for p in pr.check_repodata(rpm))
    signed = ("-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\nOrigin: x\n- -dashed\n"
              "SHA256:\n a 1 b\n-----BEGIN PGP SIGNATURE-----\n\nxx\n-----END PGP SIGNATURE-----\n")
    assert pr.cleartext(signed) == "Origin: x\n-dashed\nSHA256:\n a 1 b\n"
    assert "not a cleartext signature" in raises(pr.cleartext, "Origin: x\n")
    print("verify finds a changed Packages, package, repomd.xml or RPM; reads InRelease  OK")


def _served_tree(root: str, gpg) -> str:
    """A small repository tree as GitHub Pages would serve it, signed by a throwaway key
    of `gpg`; returns the key's armored public key file."""
    _deb_tree(os.path.join(root, "deb"))
    for arch in pr.RPM_ARCHES:
        _rpm_tree(os.path.join(root, "rpm", arch))
    _put(os.path.join(root, "ser2netweb.sources"), pr.SOURCES.format(base=pr.SITE_URL).encode())
    _put(os.path.join(root, "ser2netweb.repo"), pr.REPO_FILE.format(base=pr.SITE_URL).encode())
    gpg.run("--pinentry-mode", "loopback", "--passphrase", "", "--quick-generate-key",
            "mirror test key", "rsa2048", "sign", "1d")
    (key,) = gpg.secret_fingerprints()
    public = gpg.run("--armor", "--export", key)
    _put(os.path.join(root, f"{pr.KEYRING}.asc"), public)
    _put(os.path.join(root, f"{pr.KEYRING}.gpg"), pr.dearmor(public.decode()))
    _sign_metadata(root, gpg, key)
    asc = os.path.join(os.path.dirname(root), "key.asc")
    _put(asc, public)
    return asc


def _sign_metadata(root: str, gpg, key: str) -> None:
    for data, signature, kind in pr.metadata_files(root):
        mode = ["--clearsign"] if kind == "clearsign" else ["--armor", "--detach-sign"]
        gpg.run("--pinentry-mode", "loopback", "--passphrase", "", "--yes", "--local-user",
                key, "--digest-algo", "SHA512", *mode, "--output", signature, data)


def test_mirror():
    """mirror: the tree GitHub Pages serves, every file its metadata names, verified; a
    missing file, a changed one, a bad signature, another key or a path out of the tree
    is refused (served here from a folder instead of https://)."""
    if not (shutil.which("gpg") and shutil.which("gpgv")) or os.name == "nt":
        print("SKIP (part): mirror's test signs a small tree with gpg (POSIX only)")
        return
    import urllib.error
    saved = pr.download, pr.check_rpms
    with tempfile.TemporaryDirectory() as tmp:
        served = os.path.join(tmp, "served")
        gpg = pr.GnuPG(tmp)
        base = "https://pages.invalid/r"

        def download(url, dest):
            assert url.startswith(base + "/"), url
            src = os.path.join(served, *url[len(base) + 1:].split("/"))
            if not os.path.isfile(src):
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)  # type: ignore[arg-type]
            shutil.copyfile(src, dest)

        # (the fake .rpm files can't carry a signature: rpmkeys is test_rpm_signatures' and
        # the CI build job's)
        pr.download, pr.check_rpms = download, lambda site, keys: []
        try:
            asc = _served_tree(served, gpg)
            (key,) = gpg.secret_fingerprints()

            def run(name, **kw):
                site = os.path.join(tmp, name)
                return site, (lambda: pr.mirror(site, base, asc, key, **kw))

            site, go = run("good")
            assert go() == ["3.0.0"]
            for rel in ("deb/dists/stable/InRelease", "deb/dists/stable/Release.gpg",
                        f"deb/{pr.POOL}/ser2netweb_3.0.0_arm64.deb",
                        "rpm/aarch64/repodata/repomd.xml.asc",
                        "rpm/x86_64/ser2netweb-3.0.0-1.x86_64.rpm", "ser2netweb.repo"):
                with open(os.path.join(site, rel), "rb") as a, \
                        open(os.path.join(served, rel), "rb") as b:
                    assert a.read() == b.read(), rel
            listed = {f for f in os.listdir(os.path.join(site, "deb", "dists", "stable", "main",
                                                         "binary-amd64", "by-hash", "SHA256"))}
            assert len(listed) == 2, listed  # Packages and Packages.gz, by hash
            with open(os.path.join(site, "packages", "index.html"), encoding="utf-8") as fh:
                assert "3.0.0" in fh.read()
            assert "is not empty" in raises(go)

            def refused(name, change, restore, want, keyring=asc, fingerprint=key):
                change()
                try:
                    site = os.path.join(tmp, name)
                    msg = raises(pr.mirror, site, base, keyring, fingerprint)
                finally:
                    restore()
                assert want in msg, (name, msg)

            pool = os.path.join(served, "deb", *pr.POOL.split("/"), "ser2netweb_3.0.0_amd64.deb")
            with open(pool, "rb") as fh:
                deb = fh.read()
            moved = pool + ".away"
            refused("missing", lambda: os.replace(pool, moved), lambda: os.replace(moved, pool),
                    "ser2netweb_3.0.0_amd64.deb: HTTP Error 404")
            refused("changed", lambda: _put(pool, b"another package"), lambda: _put(pool, deb),
                    "doesn't match binary-amd64/Packages")
            repomd = os.path.join(served, "rpm", "x86_64", "repodata", "repomd.xml")
            with open(repomd, "rb") as fh:
                body = fh.read()
            refused("badsig", lambda: _put(repomd, body + b"\n"), lambda: _put(repomd, body),
                    "gpgv refuses")
            other = os.path.join(tmp, "other.asc")
            _put(other, b"-----BEGIN PGP PUBLIC KEY BLOCK-----\n\nanother key\n")
            refused("otherkey", lambda: None, lambda: None, "is not " + other, keyring=other)
            packages = os.path.join(served, "deb", "dists", "stable", "main", "binary-arm64",
                                    "Packages")
            with open(packages, "rb") as fh:
                index = fh.read()
            refused("outside", lambda: _put(packages, index.replace(
                f"Filename: {pr.POOL}/".encode(), b"Filename: ../../")),
                lambda: _put(packages, index), "outside the repository tree")
            # signed by a key, but not the expected one
            refused("signer", lambda: None, lambda: None, "the keyring holds",
                    fingerprint=pr.FINGERPRINT)
            # one architecture's chain from another deployment (each chain signed and
            # consistent on its own, as a stale cache could serve it): refused (last: the
            # served tree stays changed)
            aarch64 = os.path.join(served, "rpm", "aarch64")
            shutil.rmtree(aarch64)
            _rpm_tree(aarch64, "2.9.0")
            _sign_metadata(served, gpg, key)
            refused("mixed", lambda: None, lambda: None, "hold different releases")
        finally:
            pr.download, pr.check_rpms = saved
            gpg.close()
    print("mirror: every file the served metadata names, verified; a missing or changed "
          "file, a bad signature, another key or a path out of the tree refused  OK")


RPM4_GOOD = """ser2netweb-3.0.1-1.x86_64.rpm:
    Header V4 RSA/SHA512 Signature, key ID 711bb799: OK
    Header SHA256 digest: OK
    Header SHA1 digest: OK
    Payload SHA256 digest: OK
    MD5 digest: OK
"""
RPM6_GOOD = """ser2netweb-3.0.1-1.x86_64.rpm:
    Header OpenPGP V4 RSA/SHA512 signature, key fingerprint: b58760e7c0b0515e81d250f98164d694711bb799: OK
    Header SHA256 digest: OK
    Payload SHA256 digest: OK
"""
UNSIGNED = """ser2netweb-3.0.1-1.x86_64.rpm:
    Header SHA256 digest: OK
    Payload SHA256 digest: OK
"""


def test_rpm_signatures():
    keys = [pr.FINGERPRINT]
    for out in (RPM4_GOOD, RPM6_GOOD):
        assert pr.rpm_signature_problems("a.rpm", out, 0, keys) == [], out
    assert pr.rpm_signature_problems("a.rpm", UNSIGNED, 0, keys) == ["a.rpm: no signature"]
    other = RPM4_GOOD.replace("711bb799", "0badc0de")
    assert pr.rpm_signature_problems("a.rpm", other, 0, keys) == [
        f"a.rpm: signed by 0BADC0DE, not {pr.FINGERPRINT}"]
    nokey = RPM4_GOOD.replace("711bb799: OK", "711bb799: NOKEY")
    assert pr.rpm_signature_problems("a.rpm", nokey, 1, keys) == [
        "a.rpm: signature by 711BB799: NOKEY"]
    bad = RPM6_GOOD.replace("Payload SHA256 digest: OK", "Payload SHA256 digest: NOT OK")
    assert pr.rpm_signature_problems("a.rpm", bad, 1, keys) == [
        "a.rpm: Payload SHA256 digest: NOT OK"]
    assert pr.rpm_signature_problems("a.rpm", RPM4_GOOD, 1, keys) == [
        "a.rpm: rpmkeys -K exits 1"]
    # sign: rpmsign with the key, the passphrase in a file of gpg's home, each package at
    # its BUILDTIME (at least the key's creation); one signed by the key already is kept
    created = 1_700_000_000
    with tempfile.TemporaryDirectory() as tmp:
        site = os.path.join(tmp, "site")
        times = {"ser2netweb-3.0.0-1.x86_64.rpm": 1_600_000_000,   # before the key: clamped
                 "ser2netweb-3.0.1-1.x86_64.rpm": 1_800_000_000,
                 "ser2netweb-3.0.1-1.aarch64.rpm": 1_800_000_000}  # (signed already)
        for name, when in times.items():
            arch = name.rsplit(".", 2)[1]
            _put(os.path.join(site, "rpm", arch, name), _fake_rpm(when))
        home = os.path.join(tmp, "g")
        os.mkdir(home, 0o700)
        signs, indexed = [], []

        class Gpg:
            gpg = "/usr/bin/gpg"

            def created(self, key):
                assert key == pr.FINGERPRINT
                return created

        Gpg.home = home

        def run(cmd, **_kw):
            if cmd[0].endswith("rpmkeys"):
                signed = cmd[-1].endswith(".aarch64.rpm")
                return subprocess.CompletedProcess(cmd, 0, RPM4_GOOD if signed else UNSIGNED, "")
            arg = next(a for a in cmd if a.startswith("_gpg_sign_cmd_extra_args "))
            secret = arg.split("--passphrase-file ", 1)[1].split()[0]
            with open(secret, "rb") as fh:
                signs.append(dict(cmd=cmd, file=secret, passphrase=fh.read(),
                                  mode=os.stat(secret).st_mode & 0o777))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        saved = pr.subprocess.run, pr.program, pr.index_rpm
        pr.subprocess.run = run
        pr.program = lambda name: f"/usr/bin/{name}"
        pr.index_rpm = indexed.append
        try:
            signed, kept = pr.sign_rpms(site, Gpg(), pr.FINGERPRINT, b"s3cret", b"public key")
        finally:
            pr.subprocess.run, pr.program, pr.index_rpm = saved
        assert [os.path.basename(f) for f in kept] == ["ser2netweb-3.0.1-1.aarch64.rpm"], kept
        assert [os.path.basename(f) for f in signed] == [
            "ser2netweb-3.0.0-1.x86_64.rpm", "ser2netweb-3.0.1-1.x86_64.rpm"], signed
        assert [x["cmd"][-1] for x in signs] == signed, "one rpmsign per package"
        for seen, when in zip(signs, (created, 1_800_000_000)):
            cmd = seen["cmd"]
            assert cmd[:2] == ["/usr/bin/rpmsign", "--addsign"], cmd
            for define in (f"_gpg_name {pr.FINGERPRINT}", f"_gpg_path {home}",
                           "__gpg /usr/bin/gpg", "_gpg_digest_algo sha512"):
                assert define in cmd, define
            extra = next(a for a in cmd if a.startswith("_gpg_sign_cmd_extra_args "))
            assert extra.endswith(f" --faked-system-time {when}!"), (extra, when)
            assert seen["passphrase"] == b"s3cret", seen
            assert os.name != "posix" or seen["mode"] == 0o600, seen  # (no such modes on Windows)
            assert os.path.dirname(seen["file"]) == home and not os.path.exists(seen["file"])
            assert not any("s3cret" in a for a in cmd), "the passphrase is never an argument"
        assert indexed == [os.path.join(site, "rpm", a) for a in pr.RPM_ARCHES], indexed
        assert pr.rpm_buildtime(os.path.join(site, "rpm", "x86_64",
                                             "ser2netweb-3.0.1-1.x86_64.rpm")) == 1_800_000_000
        _put(os.path.join(tmp, "not.rpm"), b"\0" * 200)
        assert "not an rpm" in raises(pr.rpm_buildtime, os.path.join(tmp, "not.rpm"))
    print("verify takes an .rpm only with a good signature by the site's key (rpm 4 / 6); "
          "sign signs each with rpmsign (the passphrase in a file of gpg's home) at its "
          "BUILDTIME or the key's creation, keeps one signed by the key, then makes the "
          "repodata again  OK")


def _fake_rpm(buildtime: int) -> bytes:
    """A lead, an empty signature header and a main header with BUILDTIME, as
    rpm_buildtime reads them (no payload)."""
    def header(entries):
        index, store = b"", b""
        for tag, kind, value in entries:
            index += struct.pack(">iiii", tag, kind, len(store), 1)
            store += value
        return pr.RPM_HEADER_MAGIC + b"\0" * 4 + struct.pack(">II", len(entries), len(store)) \
            + index + store
    sig = header([])
    main = header([(1000, 6, b"ser2netweb\0"), (pr.RPMTAG_BUILDTIME, 4,
                                                  struct.pack(">I", buildtime))])
    return pr.RPM_LEAD_MAGIC + b"\0" * 92 + sig + b"\0" * (-len(sig) % 8) + main


def test_signing_twice_is_the_same_file():
    """Signing a package twice gives the same bytes (a cached primary.xml keeps matching
    the file), and one signed by the key already is left alone. With rpmsign, rpmkeys and
    gpg on PATH and SER2NETWEB_TEST_RPM naming a release's .rpm (package-repo.yml's build
    job sets it); elsewhere a SKIP."""
    rpm = os.environ.get("SER2NETWEB_TEST_RPM", "")
    tools = [shutil.which(t) for t in ("rpmsign", "rpmkeys", "gpg")]
    if not (rpm and os.path.isfile(rpm) and all(tools)):
        print("SKIP (part): signing twice needs rpmsign, rpmkeys, gpg and SER2NETWEB_TEST_RPM "
              "(package-repo.yml's build job)")
        return
    import time
    gpg = pr.GnuPG()
    saved = pr.index_rpm
    pr.index_rpm = lambda folder: None  # (createrepo_c isn't needed here)
    try:
        gpg.run("--pinentry-mode", "loopback", "--passphrase", "", "--quick-generate-key",
                "ser2netweb test of deterministic signing", "rsa3072", "sign", "1d")
        (key,) = gpg.secret_fingerprints()
        public = gpg.run("--armor", "--export", key)
        with tempfile.TemporaryDirectory() as tmp:
            digests = []
            for n in (1, 2):
                site = os.path.join(tmp, f"site{n}")
                os.makedirs(os.path.join(site, "rpm", "x86_64"))
                shutil.copy(rpm, os.path.join(site, "rpm", "x86_64"))
                signed, kept = pr.sign_rpms(site, gpg, key, b"", public)
                assert len(signed) == 1 and not kept, (signed, kept)
                digests.append(_sha(open(signed[0], "rb").read()))
                time.sleep(1.5)  # (another second on the clock: the signature mustn't follow it)
            assert digests[0] == digests[1], f"signed twice, two files: {digests}"
            assert digests[0] != _sha(open(rpm, "rb").read()), "not signed"
            # signed by the key already: kept as it is
            signed, kept = pr.sign_rpms(site, gpg, key, b"", public)
            assert not signed and len(kept) == 1, (signed, kept)
            assert _sha(open(kept[0], "rb").read()) == digests[0]
            _put(os.path.join(site, f"{pr.KEYRING}.asc"), public)
            assert pr.check_rpms(site, [key]) == []
            assert pr.rpm_buildtime(kept[0]) == pr.rpm_buildtime(rpm), "the main header stays"
    finally:
        pr.index_rpm = saved
        gpg.close()
    print(f"rpmsign twice on {os.path.basename(rpm)}: the same file ({digests[0][:12]}...), "
          "signed by the key; a third time it is kept as it is  OK")


# --- the workflows ---------------------------------------------------------------------------

def test_workflow():
    wf = read("package-repo.yml")
    on = wf.split("\npermissions:", 1)[0]
    assert "\n  release:\n    types: [published]\n" in on, on
    assert "\n  workflow_dispatch:\n    inputs:\n      tag:\n" in on, on
    assert "\n      website_only:\n" in on and "        type: boolean\n        default: false\n" in on
    paths = on.split("\n  pull_request:\n    paths:\n", 1)[1]
    site_paths = ("website/**", "mkdocs.yml", "requirements/docs.txt", "tools/build/build_site.py")
    for path in (".github/workflows/package-repo.yml", "packaging/**", "tools/release/package_repo.py",
                 "tests/package_repo_smoke.sh", *site_paths):
        assert f"      - {path}\n" in paths, path
    # a change of the documentation or the site on main publishes it: website-only, around
    # the repositories as published (below)
    push = on.split("\n  push:\n", 1)[1].split("  pull_request:\n", 1)[0]
    assert push.startswith("    branches: [main]\n    paths:\n"), push
    for path in ("docs/**", *site_paths):
        assert f"      - {path}\n" in push, path
    assert "pull_request_target" not in wf and "workflow_run" not in wf
    # the folders the jobs fill in the checkout hold no file of the repository
    if shutil.which("git") and os.path.exists(os.path.join(ROOT, ".git")):
        tracked = subprocess.run(["git", "ls-files", "--", "packages", "site", "web"], cwd=ROOT,
                                 capture_output=True, text=True, check=True).stdout
        assert not tracked, f"package-repo.yml builds into these folders: {tracked}"
    assert "\npermissions:\n  contents: read\n" in wf
    all_jobs = jobs(wf)
    assert set(all_jobs) == {"build", "website", "pages", "test", "deploy", "live",
                             "indexnow"}, sorted(all_jobs)
    build, site, pages, test, deploy, live, indexnow = (
        all_jobs[j] for j in ("build", "website", "pages", "test", "deploy", "live", "indexnow"))
    assert key(build, "if") == "github.event_name != 'release' || !github.event.release.prerelease"
    assert permissions(build) == {"contents": "read", "attestations": "read"}, permissions(build)
    for block in (site, pages, test, live, indexnow):
        assert permissions(block) == {}, "the workflow's contents: read"
    assert permissions(deploy) == {"pages": "write", "id-token": "write",
                                   "deployments": "read"}, permissions(deploy)
    writers = [j for j, b in all_jobs.items() if "write" in permissions(b).values()]
    assert writers == ["deploy"], writers
    # the secrets: in the signing step only, and only for a release or a run by hand on
    # main or a v* tag that isn't website-only (empty in a pull request's run, a push's and
    # another branch's)
    secret_steps = [s for s in steps(build) if "secrets." in s]
    assert len(secret_steps) == 1 and "id: sign" in secret_steps[0], secret_steps
    sign = secret_steps[0]
    release_ref = ("github.event_name == 'release' || (github.event_name == 'workflow_dispatch'"
                   " && !inputs.website_only && (github.ref == 'refs/heads/main' || "
                   "startsWith(github.ref, 'refs/tags/v')))")
    for name in ("PACKAGES_GPG_PRIVATE_KEY", "PACKAGES_GPG_PASSPHRASE", "PACKAGES_GPG_FINGERPRINT"):
        assert (f"{name}: ${{{{ ({release_ref}) && secrets.{name} || '' }}}}" in sign), name
    assert f"RELEASE_REF: ${{{{ {release_ref} }}}}" in sign
    assert wf.count("secrets.") == 3, "no other secret anywhere"
    assert 'if [ "$EVENT" = pull_request ]; then' in sign
    assert 'elif [ "$RELEASE_REF" != true ]; then' in sign
    assert sign.count("python3 tools/release/package_repo.py sign site --test-key") == 3, sign
    assert "--keyring packaging/linux/ser2netweb-archive-keyring.asc" in sign
    assert sign.count('echo "deploy=false" >> "$GITHUB_OUTPUT"') == 3
    assert sign.count('echo "deploy=true" >> "$GITHUB_OUTPUT"') == 1
    assert "::notice::The secret PACKAGES_GPG_PRIVATE_KEY is not set" in sign
    order = steps(build)
    idx = {name: next(i for i, s in enumerate(order) if marker in s) for name, marker in (
        ("fetch", "package_repo.py fetch packages"), ("provenance", "gh attestation verify"),
        ("twice", "Signing an .rpm twice"), ("build", "package_repo.py build packages site"),
        ("sign", "id: sign"), ("mirror", "id: mirror"),
        ("verify", "package_repo.py verify site"), ("upload", "name: package-repo"))}
    assert list(idx.values()) == sorted(idx.values()), idx
    # website-only (a push to main, or by hand): nothing built or signed, the repositories
    # as GitHub Pages serves them, fetched and verified against the committed key
    assert ("      WEBSITE_ONLY: ${{ github.event_name == 'push' || inputs.website_only == true }}"
            in build.split("\n    steps:\n", 1)[0])
    for name in ("fetch", "provenance", "twice", "build", "sign"):
        assert "        if: env.WEBSITE_ONLY != 'true'\n" in order[idx[name]], name
    mirror = order[idx["mirror"]]
    assert "        if: env.WEBSITE_ONLY == 'true'\n" in mirror and "secrets." not in mirror
    assert "if python3 tools/release/package_repo.py mirror site; then" in mirror
    assert "RELEASE_REF: ${{ github.ref == 'refs/heads/main' || " \
           "startsWith(github.ref, 'refs/tags/v') }}" in mirror
    assert mirror.count('echo "deploy=true" >> "$GITHUB_OUTPUT"') == 1
    verify_step = order[idx["verify"]]
    assert "DEPLOY: ${{ steps.sign.outputs.deploy || steps.mirror.outputs.deploy }}" in verify_step
    assert 'if [ "$DEPLOY" = true ] || [ "$WEBSITE_ONLY" = true ]; then' in verify_step
    assert "      version: ${{ steps.fetch.outputs.version || steps.mirror.outputs.version }}" in build
    for name in ("package-repo", "website", "pages"):
        upload = wf.split(f"          name: {name}\n          path: ", 1)[1].split("\n\n", 1)[0]
        assert "          retention-days: 7\n" in upload + "\n", name
    assert "include-hidden-files" not in wf, "the tested tree is the deployed one"
    # the website: built in a job without secrets (the MkDocs packages run there only), for
    # the newest release in the repositories, then merged around the repository tree, whose
    # files keep their paths and bytes, in a job that runs no third-party package; that
    # tree is what the containers test and GitHub Pages gets
    assert needs(site) == ["build"] and needs(pages) == ["build", "website"], needs(pages)
    assert "pip install --require-hashes --only-binary=:all: -r requirements/docs.txt" in site
    assert 'VERSION: ${{ needs.build.outputs.version }}' in site
    assert 'run: python tools/build/build_site.py build web --version "$VERSION"' in site
    assert "name: website\n          path: web/\n" in site
    assert "pip install" not in pages and "requirements/docs" not in pages and "requirements-docs" not in pages
    for name, path in (("package-repo", "site"), ("website", "web")):
        assert f"name: {name}\n          path: {path}\n" in pages, name
    merge = [s for s in steps(pages) if "build_site.py merge" in s]
    assert len(merge) == 1 and "python3 tools/build/build_site.py merge web site" in merge[0]
    publish = next(s for s in steps(pages) if "actions/upload-pages-artifact@" in s)
    assert "if: needs.build.outputs.deploy == 'true'" in publish and "path: site/" in publish
    assert steps(pages).index(merge[0]) < steps(pages).index(publish)
    assert wf.count("actions/upload-pages-artifact@") == 1
    for block in (test, live):
        assert "name: pages\n          path: site\n" in block and "package-repo" not in block
    assert '--signer-workflow "$GITHUB_REPOSITORY/.github/workflows/release.yml"' in build
    # rpmsign (sign) and rpmkeys (verify) come with the runner's rpm package
    assert "--no-install-recommends apt-utils createrepo-c rpm >/dev/null" in build
    # signing twice gives the same file, with the real tools and a release's rpm
    twice = next(s for s in steps(build) if "Signing an .rpm twice" in s)
    assert 'SER2NETWEB_TEST_RPM="$rpm" python3 tests/packaging/test_package_repo.py' in twice, twice
    assert "      deploy: ${{ steps.sign.outputs.deploy || steps.mirror.outputs.deploy }}" in build
    # every tree is tested in the containers before it is deployed, never from a PR
    assert needs(test) == ["build", "pages"], needs(test)
    assert needs(deploy) == ["build", "pages", "test"], needs(deploy)
    assert key(deploy, "if") == ("github.event_name != 'pull_request' && "
                                 "needs.build.outputs.deploy == 'true'"), key(deploy, "if")
    assert "\n    environment:\n      name: github-pages\n" in deploy
    assert [s for s in steps(deploy)] and "actions/checkout" not in deploy
    assert "actions/deploy-pages@" in deploy
    images = re.search(r'image: \[([^\]]*)\]', test).group(1)
    for image in ("debian:12", "ubuntu:24.04", "fedora:latest", "almalinux:9", "opensuse/leap:15.6"):
        assert f'"{image}"' in images, image
    assert 'run: sh tests/package_repo_smoke.sh site "$IMAGE" "$VERSION"' in test
    assert needs(live) == ["build", "deploy"]
    assert 'run: sh tests/package_repo_smoke.sh --live site "$IMAGE" "$VERSION"' in live
    # the website's pages as deployed, waited for as the repository files are
    pages_live = next(st for st in steps(live) if "for page in" in st)
    assert 'until curl -fsS "https://haliskilic.github.io/ser2netweb/$page"' in pages_live
    assert 'if [ "$i" -ge 60 ]; then' in pages_live and "sleep 20" in pages_live
    for block in all_jobs.values():
        if "actions/checkout@" in block:
            assert "persist-credentials: false" in block
        for step in steps(block):
            run = step.split("        run: ", 1)[1] if "        run: " in step else ""
            assert "${{" not in run, f"an expression in run: {step}"
    concurrency = wf.split("\nconcurrency:\n", 1)[1].split("\n\n", 1)[0]
    assert "|| 'package-repo' }}" in concurrency
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in concurrency
    # website-only runs wait in a group of their own: a docs push never replaces a waiting
    # release run; the deploy jobs of both take turns, never cancelled
    assert ("|| (github.event_name == 'push' || inputs.website_only) && 'package-repo-website'"
            in concurrency), concurrency
    assert ("    concurrency:\n      group: package-repo-pages\n      cancel-in-progress: false\n"
            in deploy)
    # the mirror's time, before its first try: the deploy job's guard compares with it
    assert "      mirrored_at: ${{ steps.mirror.outputs.mirrored_at }}" in build
    mirror_run = mirror.split("        run: |\n", 1)[1]
    assert mirror_run.index('echo "mirrored_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"') < \
        mirror_run.index("for try in")
    # IndexNow: the pages that differ from the published ones, found before the deployment
    # (only for a tree that is deployed), sent once job live has seen them served; neither
    # can fail the run
    changed = next(st for st in steps(pages) if "build_site.py changed site" in st)
    keep = next(st for st in steps(pages) if "name: indexnow\n" in st)
    for step in (changed, keep):
        assert "if: needs.build.outputs.deploy == 'true' && github.event_name != 'pull_request'" in step
    assert "continue-on-error: true" in changed and "> indexnow-urls.txt" in changed
    assert "timeout-minutes: 5" in changed, "a slow site can't hold up the deployment"
    assert "continue-on-error: true" in keep, "nor can a failed upload of the list"
    assert steps(pages).index(merge[0]) < steps(pages).index(changed) < steps(pages).index(keep)
    assert needs(indexnow) == ["build", "pages", "live"], needs(indexnow)
    assert key(indexnow, "if") == ("github.event_name != 'pull_request' && "
                                   "needs.build.outputs.deploy == 'true'"), key(indexnow, "if")
    assert key(indexnow, "continue-on-error") == "true"
    assert "run: python3 tools/build/build_site.py indexnow indexnow/indexnow-urls.txt" in indexnow
    assert "secrets." not in indexnow and "secrets." not in pages
    guard = steps(deploy)[0]
    assert "if: needs.build.outputs.mirrored_at != ''" in guard
    assert "SINCE: ${{ needs.build.outputs.mirrored_at }}" in guard
    assert "actions/deploy-pages@" in steps(deploy)[1]
    _guard_refuses_a_later_deployment(guard)
    print("package-repo.yml: secrets in the signing step only (never a PR's), pages write in the "
          "deploy job only, after the container tests  OK")


def _guard_refuses_a_later_deployment(guard: str) -> None:
    """The deploy job's guard, its script run with a stand-in for `gh api` (canned
    deployments, filtered by the real jq): a github-pages deployment that succeeded, or
    was superseded, after the mirror refuses the tree, and so does a list that can't be read or
    is empty (the run's own deployment is always in it); an older one, the run's own (in
    progress) and a failed one don't."""
    bash, jq = shutil.which("bash"), shutil.which("jq")
    if not bash or not jq or os.name == "nt":
        print("SKIP (part): the deploy guard's script needs bash and jq")
        return
    script = textwrap.dedent(guard.split("        run: |\n", 1)[1])
    since = "2026-12-14T20:00:00Z"
    cases = {  # deployment id -> its newest status, newest deployment first
        "passes": [(3, "in_progress", "2026-12-14T20:30:00Z"),
                   (2, "failure", "2026-12-14T20:10:00Z"),
                   (1, "success", "2026-12-14T19:00:00Z")],
        "deployed": [(3, "in_progress", "2026-12-14T20:30:00Z"),
                     (2, "success", "2026-12-14T20:10:00Z"),
                     (1, "inactive", "2026-12-14T20:10:00Z")],
        "superseded": [(3, "in_progress", "2026-12-14T20:30:00Z"),
                       (1, "inactive", "2026-12-14T20:05:00Z")],
        "at the second": [(2, "success", since)],
        "empty list": [],
        "list fails": [(1, "success", "2026-12-14T19:00:00Z")],
    }
    for name, deployments in cases.items():
        with tempfile.TemporaryDirectory() as tmp:
            _put(os.path.join(tmp, "deployments.json"),
                 json.dumps([{"id": d} for d, _, _ in deployments]).encode())
            for d, state, at in deployments:
                _put(os.path.join(tmp, f"statuses-{d}.json"),
                     json.dumps([{"state": state, "created_at": at},
                                 {"state": "queued", "created_at": "2026-01-01T00:00:00Z"}]
                                ).encode())
            gh = os.path.join(tmp, "gh")
            with open(gh, "w", encoding="utf-8") as fh:
                fh.write('#!/bin/sh\n[ "$1" = api ] && [ "$3" = --jq ] || exit 2\n'
                         'case "$FAIL_LIST$2" in 1*environment=*) echo "HTTP 502" >&2; exit 1 ;; esac\n'
                         'case "$2" in\n'
                         '  "repos/o/r/deployments?environment=github-pages&per_page=10") '
                         'f=deployments.json ;;\n'
                         '  repos/o/r/deployments/*/statuses?per_page=1) '
                         'id=${2#repos/o/r/deployments/}; f=statuses-${id%%/*}.json ;;\n'
                         '  *) echo "unexpected: $2" >&2; exit 3 ;;\n'
                         'esac\n'
                         f'exec {jq} -r "$4" "$DIR/$f"\n')
            os.chmod(gh, 0o755)
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], DIR=tmp,
                       GITHUB_REPOSITORY="o/r", GH_TOKEN="x", SINCE=since,
                       FAIL_LIST="1" if name == "list fails" else "")
            p = subprocess.run([bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                               env=env, capture_output=True, text=True, timeout=60)
        if name == "passes":
            assert p.returncode == 0 and not p.stdout.strip(), (name, p.returncode, p.stdout,
                                                                p.stderr)
        elif name in ("empty list", "list fails"):
            assert p.returncode == 1, (name, p.returncode, p.stdout, p.stderr)
        else:
            assert p.returncode == 1 and "::error::GitHub Pages was deployed again" in p.stdout, \
                (name, p.returncode, p.stdout, p.stderr)


def _one_failing_start_keeps_the_rest(channels: str, loop: str) -> None:
    """The step's script with a stand-in for gh that can't start one workflow: the ones
    after it are started all the same, and a warning names the one that wasn't."""
    bash = shutil.which("bash")
    if not bash or os.name == "nt":
        print("SKIP (part): the channels step's script needs bash")
        return
    script = textwrap.dedent(channels.split("        run: |\n", 1)[1])
    workflows = re.findall(r"[\w.-]+\.yml", loop)
    with tempfile.TemporaryDirectory() as tmp:
        gh = os.path.join(tmp, "gh")
        with open(gh, "w", encoding="utf-8") as fh:
            fh.write('#!/bin/sh\necho "$*" >> "$LOG"\n[ "$3" != "$FAILING" ]\n')
        os.chmod(gh, 0o755)
        log = os.path.join(tmp, "log")
        env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], LOG=log,
                   FAILING=workflows[1], GITHUB_REF_NAME="v9.9.9")
        # (as GitHub runs a step's script)
        p = subprocess.run([bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                           env=env, capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
        with open(log, encoding="utf-8") as fh:
            calls = fh.read().splitlines()
    assert calls == [f"workflow run {w} --ref main -f tag=v9.9.9" for w in workflows], calls
    out = p.stdout.splitlines()
    assert [ln for ln in out if ln.startswith("::warning::")] == [
        ln for ln in out if workflows[1] in ln] and len(out) == len(workflows), out
    assert sum(ln.startswith("started ") for ln in out) == len(workflows) - 1, out


def test_release_starts_it():
    release = jobs(read("release.yml"))
    channels = release["channels"]
    assert needs(channels) == ["verify", "publish"], needs(channels)
    assert key(channels, "if") == ("github.event_name == 'push' && "
                                   "needs.verify.outputs.prerelease != 'true'"), channels
    assert permissions(channels) == {"actions": "write"}, permissions(channels)
    assert "uses:" not in channels and "actions/checkout" not in channels
    loop = next(line for line in channels.splitlines() if "for workflow in" in line)
    assert "package-repo.yml" in loop.split(), loop
    assert 'gh workflow run "$workflow" --ref main -f tag="$GITHUB_REF_NAME"' in channels
    assert "channels" not in {n for job in release for n in needs(release[job])}
    _one_failing_start_keeps_the_rest(channels, loop)
    # what it starts: on main, which the github-pages environment allows
    assert "\n  workflow_dispatch:\n" in read("package-repo.yml").split("\npermissions:", 1)[0]
    smoke = text(os.path.join("tests", "package_repo_smoke.sh"))
    assert 'python3 tools/release/package_repo.py commands "$family"' in smoke
    assert "InRelease" in smoke and "repomd.xml" in smoke and "--network host" in smoke
    print("release.yml starts package-repo.yml on main once a release (not a pre-release) is out  OK")


if __name__ == "__main__":
    test_select()
    test_checksums()
    test_committed_key()
    test_repository_files()
    test_documented_commands()
    test_verify_finds_mismatches()
    test_mirror()
    test_rpm_signatures()
    test_signing_twice_is_the_same_file()
    test_workflow()
    test_release_starts_it()
    print("\nPASS: package repositories")
