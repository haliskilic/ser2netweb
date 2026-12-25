"""The command line of updates (no real GitHub: tests/_fake_github.py on 127.0.0.1).

  * --check-update: one check with config.json's update settings (the defaults without
    one), what it found and how to update this installation; exit code 0 up to date, 2 a
    newer release, 1 a failed check or a config.json that can't be read; with the mode off
    it still checks (it was asked), the configured sources only;
  * --make-update-mirror DIR [--version X]: fills a folder that verify accepts, keeps the
    files there already, removes only the files of the release it replaces, refuses an
    unattested or altered file, a pre-release and a name with a path (nothing is written
    outside DIR, a bad download is not kept);
  * --version alone still prints the version; X goes with --make-update-mirror only;
  * both options give a standalone Linux binary the system's CA certificates first
    (SSL_CERT_FILE), as the server gets them at its start.

Run: python3 tests/updates/test_update_cli.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._fake_github import FakeGitHub, release_files

from ser2netweb import __version__, cli
from ser2netweb.updates import MANIFEST, SUMS
from ser2netweb.updates.manifest import verify_folder
from ser2netweb.updates.version import parse as parse_v

V = parse_v(__version__)
MINOR = f"{V.major}.{V.minor + 1}.0"


def _run(argv):
    out, err = io.StringIO(), io.StringIO()

    class Buffer(io.BytesIO):
        pass
    raw = Buffer()
    fake_stdout = types.SimpleNamespace(buffer=raw, flush=lambda: None,
                                        write=out.write)
    old = sys.stdout
    sys.stdout = fake_stdout
    try:
        with contextlib.redirect_stderr(err):
            code = argv()
    finally:
        sys.stdout = old
    return code, raw.getvalue().decode("utf-8") + out.getvalue(), err.getvalue()


def test_command_line():
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(MINOR)
        data = os.path.join(tmp, "data")
        os.makedirs(data)
        config = os.path.join(data, "config.json")
        # no config.json: the defaults (notify, GitHub)
        code, out, _err = _run(lambda: cli.check_update(config, api=gh.url, site=gh.url))
        assert code == 2 and f"ser2netweb {MINOR} is available (minor release" in out, out
        assert "release notes: https://github.com/haliskilic/ser2netweb/releases/tag/v" in out
        assert "to update this installation (" in out, out
        gh.publish(__version__)
        code, out, _err = _run(lambda: cli.check_update(config, api=gh.url, site=gh.url))
        assert code == 0 and "up to date" in out, out
        with open(config, "w", encoding="utf-8") as fh:
            json.dump({"updates": {"mode": "off", "sources": [
                {"kind": "folder", "path": os.path.join(tmp, "none")}]}}, fh)
        n = len(gh.requests)
        code, out, _err = _run(lambda: cli.check_update(config, api=gh.url, site=gh.url))
        assert code == 1 and "the check failed" in out and "mode is off" in out, out
        assert len(gh.requests) == n, "only the configured source"
        # a config.json with a byte order mark is read, as the start reads it
        with open(config, encoding="utf-8") as fh:
            text = fh.read()
        with open(config, "w", encoding="utf-8-sig") as fh:
            fh.write(text)
        code, out, err = _run(lambda: cli.check_update(config, api=gh.url, site=gh.url))
        assert code == 1 and "mode is off" in out and "can't be read" not in err, (out, err)
        code, _out, err = _run(lambda: cli.update(config, source_dir=os.path.join(tmp, "none")))
        assert code == 1 and "is not a folder" in err, err
        with open(config, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        code, out, err = _run(lambda: cli.check_update(config, api=gh.url, site=gh.url))
        assert code == 1 and "can't be read" in err, (out, err)

        # --make-update-mirror: the latest release, then another, into the same folder
        gh.publish(MINOR)
        mirror = os.path.join(tmp, "mirror")
        os.makedirs(mirror)
        with open(os.path.join(mirror, "keep-me.txt"), "w") as fh:
            fh.write("not ours")
        code, out, err = _run(lambda: cli.make_update_mirror(mirror, None, api=gh.url,
                                                             site=gh.url))
        assert code == 0, (out, err)
        assert f"holds ser2netweb {MINOR}" in out and verify_folder(mirror) == [], out
        n = len(gh.requests)
        code, out, err = _run(lambda: cli.make_update_mirror(mirror, None, api=gh.url,
                                                             site=gh.url))
        assert code == 0 and out.count("there already") == 9, out
        assert not any("/files/" in p and not p.endswith(MANIFEST) and not p.endswith(SUMS)
                       for _m, p, _h in gh.requests[n:]), "nothing downloaded again"
        later = f"{V.major}.{V.minor + 1}.1"
        gh.publish(later, latest=False)
        code, out, err = _run(lambda: cli.make_update_mirror(mirror, later, api=gh.url,
                                                             site=gh.url))
        assert code == 0 and f"holds ser2netweb {later}" in out, (out, err)
        names = set(os.listdir(mirror))
        assert f"ser2netweb_{later}_amd64.deb" in names and f"ser2netweb_{MINOR}_amd64.deb" \
            not in names, "the release before's files removed"
        assert "keep-me.txt" in names, "only files a manifest listed are removed"
        assert verify_folder(mirror) == []
        # refused: an unattested file, another hash, a pre-release, a name with a path
        bad = os.path.join(tmp, "bad")
        gh.publish("9.0.0", latest=False, attest=False)
        code, _out, err = _run(lambda: cli.make_update_mirror(bad, "9.0.0", api=gh.url,
                                                              site=gh.url))
        assert code == 1 and "no attestation" in err, err
        assert not os.path.exists(os.path.join(bad, MANIFEST))
        every = gh.publish("9.0.1", latest=False)
        wheel = next(n for n in every if n.endswith(".whl"))
        gh.releases["v9.0.1"]["files"][wheel] = b"x" * len(every[wheel])  # the same size
        code, _out, err = _run(lambda: cli.make_update_mirror(bad, "9.0.1", api=gh.url,
                                                              site=gh.url))
        assert code == 1 and "another SHA-256" in err, err
        gh.no_digests = True   # (GitHub's API without digests: the download's hash decides)
        code, _out, err = _run(lambda: cli.make_update_mirror(bad, "9.0.1", api=gh.url,
                                                              site=gh.url))
        assert code == 1 and wheel in err and "SHA-256" in err, err
        assert not os.path.exists(os.path.join(bad, wheel)) and not os.path.exists(
            os.path.join(bad, wheel + ".part")), "a bad download is not kept"
        code, _out, err = _run(lambda: cli.make_update_mirror(bad, "9.1.0-rc.1", api=gh.url,
                                                              site=gh.url))
        assert code == 1 and "pre-release" in err, err
        files, manifest, sums = release_files("9.0.2")
        d = json.loads(manifest)
        d["assets"]["wheel"]["name"] = "../escape.whl"
        gh.publish("9.0.2", latest=False, manifest=json.dumps(d).encode())
        code, _out, err = _run(lambda: cli.make_update_mirror(bad, "9.0.2", api=gh.url,
                                                              site=gh.url))
        assert code == 1 and not os.path.exists(os.path.join(tmp, "escape.whl")), err
    # the option itself: --version alone prints the version; X only with the mirror
    code, out, _err = _run(lambda: _parse(["--version"]))
    assert code == 0 and out.strip() == f"ser2netweb {__version__}", out
    for argv in (["--version", "1.2.3"], ["--make-update-mirror", "d", "--version"]):
        code, _out, err = _run(lambda argv=argv: _parse(argv))
        assert code == 2 and "--version" in err, (argv, err)
    args = cli.parse_args(["--make-update-mirror", "d", "--version", "1.2.3"])
    assert (args.make_update_mirror, args.version, args.check_update) == ("d", "1.2.3", False)
    assert cli.parse_args(["--check-update"]).check_update is True
    # a standalone Linux binary's requests get the system's CA certificates, as the server's
    # do at its start: SSL_CERT_FILE set to the bundle found, unless the admin set their own
    env: dict = {}
    found = cli.system_ca_certificates(frozen=True, platform="linux", environ=env)
    assert found == env.get("SSL_CERT_FILE") and (found is None or os.path.isfile(found)), env
    own = {"SSL_CERT_FILE": "/x/ca.pem"}
    assert cli.system_ca_certificates(frozen=True, platform="linux", environ=own) is None
    assert own == {"SSL_CERT_FILE": "/x/ca.pem"}
    for frozen, platform in ((False, "linux"), (True, "win32"), (True, "darwin")):
        env = {}
        assert cli.system_ca_certificates(frozen=frozen, platform=platform,
                                          environ=env) is None and env == {}, (frozen, platform)
    # ... and both options ask for them before they make a request
    calls: list = []
    kept = cli.system_ca_certificates, cli.check_update, cli.make_update_mirror
    cli.system_ca_certificates = lambda: calls.append("ca")
    cli.check_update = lambda config: calls.append("check") or 0
    cli.make_update_mirror = lambda folder, version: calls.append("mirror") or 0
    try:
        with tempfile.TemporaryDirectory() as tmp:
            assert cli.main(["--check-update", "--data-dir", tmp]) == 0
            assert cli.main(["--make-update-mirror", os.path.join(tmp, "m"),
                             "--data-dir", tmp]) == 0
    finally:
        cli.system_ca_certificates, cli.check_update, cli.make_update_mirror = kept
    assert calls == ["ca", "check", "ca", "mirror"], calls
    print("command line: --check-update (0 up to date, 2 newer, 1 failed or unreadable, the "
          "configured sources only); --make-update-mirror fills a folder verify accepts, "
          "keeps what is there, removes only the replaced release's files, refuses an "
          "unattested or altered file, a pre-release and a name with a path; --version; the "
          "system's CA certificates for a standalone Linux binary  OK")


def _parse(argv):
    try:
        cli.parse_args(argv)
    except SystemExit as e:
        return e.code
    return None


def main():
    test_command_line()
    print("\nPASS: --check-update, --make-update-mirror")


if __name__ == "__main__":
    main()
