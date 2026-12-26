"""The .deb and .rpm packages of the Linux executable (packaging/, tools/build/build_packages.py).

  * the unit they install is packaging/systemd/ser2netweb-standalone.service running
    /usr/bin/ser2netweb --data-dir /var/lib/ser2netweb, nothing else changed (the user, the
    StateDirectory, the sandbox), and systemd-analyze verify accepts it (Linux, where
    systemd-analyze is installed); the privileged helper's unit (CAN buses) is
    packaging/systemd/ser2netweb-helper-standalone.service running /usr/bin/ser2netweb helper, as
    root with CAP_NET_ADMIN only, nothing else changed;
  * packaging/linux/nfpm.yaml installs exactly the executable, those units, the sysusers.d and
    tmpfiles.d entries (the account ser2netweb with its home /var/lib/ser2netweb, the folder
    0700 and the account's), the licences, the documentation (every page of docs/ but its
    README.md, in English and in Turkish, laid out as in docs/ so that their links work:
    GUIDE.md and the topic guides, user-guide/, use-cases/, maintainers/, and in tr/
    REHBER.md and the topic guides, kilavuz/, use-cases/, maintainers/) in
    /usr/share/doc/ser2netweb and the examples of packaging/can/ in its examples/ (the
    helper's allow-list, systemd-networkd's settings of a CAN interface), takes its version
    from ser2netweb/__init__.py, and names no other package (no Provides, Conflicts,
    Replaces, Breaks: the classic ser2net daemon's package is unrelated); the .rpm owns
    every folder of /usr/share/doc/ser2netweb that gets a file, and no other (rpm owns only
    the folders a package lists, and leaves the others behind at a removal, #293);
  * the file names are the formats' own, with the version as tagged (no "~");
  * the scripts (POSIX sh) never enable or start a service: on an install and an upgrade
    they make the account (systemd-sysusers, else groupadd / useradd) and the folder
    (systemd-tmpfiles, else mkdir / chown / chmod) and reload systemd, an upgrade restarts
    ser2netweb and its helper only when they run (try-restart), a removal disables and stops
    both and leaves the data and the account; as dpkg and rpm call them (configure <old>,
    remove, upgrade; 1, 2, 0),
    run with stand-ins for those programs (Linux);
  * with SER2NETWEB_NFPM=<nfpm> (and dpkg-deb for a look inside), the packages of a stand-in
    executable: their files, version and dependencies; the .rpm's header (read here, no rpm
    tool needed): its files, and the folders it owns.
What only an install shows (dpkg / rpm in clean Debian, Ubuntu, Fedora and AlmaLinux
containers, and on a real systemd) is CI's (tests/package_smoke.sh).

Run: python3 tests/packaging/test_packages.py   (binds nothing)
"""
import glob
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools", "build"))
sys.path.insert(0, os.path.join(ROOT, "tools", "release"))

import build_packages
import release_guard
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests.packaging.test_systemd_units import parse

PKG = os.path.join(ROOT, "packaging", "linux")
SCRIPTS = ("postinstall.sh", "preremove.sh", "postremove.sh")
WANT_FILES = {
    "/usr/bin/ser2netweb", "/usr/lib/systemd/system/ser2netweb.service",
    "/usr/lib/systemd/system/ser2netweb-helper.service",
    "/usr/share/doc/ser2netweb/examples/helper.json",
    "/usr/share/doc/ser2netweb/examples/80-can.network",
    "/usr/share/doc/ser2netweb/examples/helper-usbip.conf",
    "/usr/lib/sysusers.d/ser2netweb.conf", "/usr/lib/tmpfiles.d/ser2netweb.conf",
    *(f"/usr/share/doc/ser2netweb/{n}" for n in (
        "LICENSE", "NOTICE", "COMMERCIAL_LICENSE.md", "THIRD-PARTY-NOTICES.md",
        "THIRD-PARTY-LICENSES.txt"))}
# the documentation, offline, laid out as docs/ has it (the pages' relative links work): every
# page of docs/ but README.md (the folder's index on GitHub), in English and in Turkish
DOCS = sorted(os.path.relpath(os.path.join(folder, name), os.path.join(ROOT, "docs"))
              .replace(os.sep, "/")
              for folder, _, names in os.walk(os.path.join(ROOT, "docs"))
              for name in names if name.endswith(".md") and
              (folder, name) != (os.path.join(ROOT, "docs"), "README.md"))
WANT_FILES |= {f"/usr/share/doc/ser2netweb/{page}" for page in DOCS}
DOC = "/usr/share/doc/ser2netweb"


def doc_folders(paths):
    """The folders of /usr/share/doc/ser2netweb (and it itself) that `paths` put a file in."""
    found = set()
    for path in paths:
        folder = os.path.dirname(path)
        while folder == DOC or folder.startswith(DOC + "/"):
            found.add(folder)
            folder = os.path.dirname(folder)
    return found


# what the .rpm owns (rpm owns only the folders a package lists)
WANT_DIRS = doc_folders(WANT_FILES)


def read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as fh:
        return fh.read()


def test_unit():
    text = build_packages.unit()
    unit = parse_text(text)
    standalone = parse(build_packages.STANDALONE_UNIT)
    start = dict(unit["Service"])["ExecStart"]
    assert start == "/usr/bin/ser2netweb --data-dir /var/lib/ser2netweb", start
    assert "/usr/local/" not in text, "nothing of the install script's paths"
    swapped = [(k, v.replace("/usr/local/bin/", "/usr/bin/")) for k, v in standalone["Service"]]
    assert unit["Service"] == swapped and unit["Unit"] == standalone["Unit"] and \
        unit["Install"] == standalone["Install"], "only the executable's path differs"
    assert "sudo systemctl enable --now ser2netweb" in text
    with tempfile.TemporaryDirectory() as tmp:  # the same rules as the units in systemd/
        path = os.path.join(tmp, "ser2netweb.service")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        _verify(path)
    print("packaged unit: the standalone unit with ExecStart=/usr/bin/ser2netweb --data-dir "
          "/var/lib/ser2netweb, nothing else changed  OK")


def test_helper_unit():
    text = build_packages.helper_unit()
    unit = parse_text(text)
    standalone = parse(build_packages.HELPER_UNIT)
    service = dict(unit["Service"])
    assert service["ExecStart"] == "/usr/bin/ser2netweb helper", service["ExecStart"]
    assert "User" not in service and service["Group"] == "ser2netweb", service
    assert service["CapabilityBoundingSet"] == "CAP_NET_ADMIN", service
    assert "/usr/local/" not in text, "nothing of the install script's paths"
    swapped = [(k, v.replace("/usr/local/bin/", "/usr/bin/")) for k, v in standalone["Service"]]
    assert unit["Service"] == swapped and unit["Unit"] == standalone["Unit"] and \
        unit["Install"] == standalone["Install"], "only the executable's path differs"
    assert "sudo systemctl enable --now ser2netweb-helper" in text
    assert "/usr/share/doc/ser2netweb/examples/helper.json" in text
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "ser2netweb-helper.service")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        _verify(path)
    print("packaged helper unit: packaging/systemd/ser2netweb-helper-standalone.service with "
          "ExecStart=/usr/bin/ser2netweb helper, root with CAP_NET_ADMIN only  OK")


def parse_text(text):
    with tempfile.NamedTemporaryFile("w", suffix=".service", delete=False,
                                     encoding="utf-8") as fh:
        fh.write(text)
    try:
        return parse(fh.name)
    finally:
        os.unlink(fh.name)


def _verify(path):
    exe = shutil.which("systemd-analyze")
    if not sys.platform.startswith("linux") or exe is None:
        print("SKIP systemd-analyze verify of the packaged unit: no systemd-analyze here")
        return
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if not os.access("/usr/bin/ser2netweb", os.X_OK):  # (as test_systemd_units does)
        text = text.replace("ExecStart=/usr/bin/ser2netweb ", "ExecStart=/bin/sh ")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    p = subprocess.run([exe, "verify", "--man=no", path], capture_output=True, text=True,
                       timeout=60)
    name = os.path.basename(path)
    own = [ln for ln in (p.stdout + p.stderr).splitlines() if name in ln]
    assert p.returncode == 0 and not own, p.stdout + p.stderr
    print(f"packaged {name}: systemd-analyze verify  OK")


def _config():
    """nfpm.yaml's top-level keys, its contents' file entries (src, dst, packager) and its
    folder entries (type: dir; dst, packager, mode) (the file's own simple YAML: block
    style, two-space indents)."""
    text = read(PKG, "nfpm.yaml")
    keys = re.findall(r"(?m)^([a-z_]+):", text)
    entries, dirs = [], []
    for block in re.split(r"(?m)^  - ", text.split("\ncontents:\n", 1)[1].split("\nscripts:", 1)[0])[1:]:
        fields = dict(re.findall(r"(?m)^\s*(src|dst|packager|expand|type|mode): (\S+)",
                                 "    " + block))
        (dirs if fields.get("type") == "dir" else entries).append(fields)
    return text, keys, entries, dirs


def _is_glob(src):
    return re.search(r"[*?\[]|(?<!\$)\{", src) is not None  # (not ${VARIABLE})


def _globbed(pattern):
    """The files an nfpm glob names (its {a,b,...} alternatives too, which glob.glob lacks;
    each of them has to name a file)."""
    m = re.search(r"\{([^{}]*)\}", pattern)
    if not m:
        return glob.glob(os.path.join(ROOT, pattern))
    found = []
    for alt in m.group(1).split(","):
        each = _globbed(pattern[:m.start()] + alt + pattern[m.end():])
        assert each, f"no file for {alt} in {pattern}"
        found += each
    return found


def test_config():
    text, keys, entries, dirs = _config()
    assert re.search(r"(?m)^name: ser2netweb$", text)
    assert re.search(r"(?m)^version: \$\{SER2NETWEB_VERSION\}$", text)
    assert re.search(r"(?m)^version_schema: semver$", text), "3.0.0-rc.1 -> 3.0.0~rc.1"
    assert re.search(r"(?m)^arch: \$\{SER2NETWEB_ARCH\}$", text)
    assert re.search(r"(?m)^license: AGPL-3.0-only$", text)
    for key in ("provides", "conflicts", "replaces", "breaks"):
        assert not re.search(rf"(?m)^\s*{key}:", text), f"nfpm.yaml names other packages ({key})"
    assert not re.search(r"(?mi)^\s*-\s*ser2net\b(?!web)", text), "no other package by name"
    dsts = set()
    for e in entries:  # (a glob's files go into its dst folder: nfpm keeps their names)
        if _is_glob(e["src"]):
            found = _globbed(e["src"])
            assert found and e["dst"].endswith("/"), e
            dsts |= {e["dst"] + os.path.basename(f) for f in found}
        else:
            dsts.add(e["dst"])
    want = WANT_FILES | {"/usr/share/doc/ser2netweb/copyright"}
    assert dsts == want, f"not as wanted: {sorted(dsts ^ want)}"
    # the documentation's globs, each folder of docs/ into its place
    docs = {e["src"]: e["dst"] for e in entries if e["src"].startswith("docs/")}
    for src, dst in docs.items():
        assert _is_glob(src) and src.endswith(".md"), f"docs/: a glob of its pages ({src})"
        folder = src.rsplit("/", 1)[0].removeprefix("docs")
        assert dst == f"/usr/share/doc/ser2netweb{folder}/", (src, dst)
    for page in ("GUIDE.md", "CAN.md", "user-guide/index.md", "use-cases/index.md",
                 "maintainers/PACKAGING.md", "tr/REHBER.md", "tr/CAN.md", "tr/kilavuz/index.md",
                 "tr/use-cases/index.md", "tr/maintainers/PACKAGING.md"):
        assert page in DOCS, page
    assert "README.md" not in DOCS and not any(p.startswith("screenshots/") for p in DOCS)
    for e in entries:
        src = e["src"]
        if _is_glob(src):
            continue
        if src.startswith("${"):
            assert e.get("expand") == "true", e
            assert src[2:-1] in ("SER2NETWEB_BINARY", "SER2NETWEB_UNIT", "SER2NETWEB_HELPER_UNIT",
                                 "SER2NETWEB_LICENSES")
        else:
            assert os.path.isfile(os.path.join(ROOT, src)), src
    assert {e["dst"]: e.get("packager") for e in entries}[
        "/usr/share/doc/ser2netweb/copyright"] == "deb"
    for name in SCRIPTS:
        kind = name.removesuffix(".sh")
        assert f"  {kind}: packaging/linux/{name}\n" in text, name
    assert read(PKG, "sysusers.conf").splitlines()[-1] == \
        'u ser2netweb - "ser2netweb serial-to-network bridge" /var/lib/ser2netweb'
    assert read(PKG, "tmpfiles.conf").splitlines()[-1] == \
        "d /var/lib/ser2netweb 0700 ser2netweb ser2netweb -"
    assert {e["src"] for e in entries if "/examples/" in e["dst"]} == {
        "packaging/can/helper.json", "packaging/can/80-can.network",
        "packaging/can/helper-usbip.conf"}
    # (#293) the .rpm owns the folders of the documentation: every one that gets a file (the
    # .deb has them anyway; rpm owns only those listed, and leaves the others behind when
    # the package is removed); nothing but those (/usr/bin and co. are the system's)
    got, want = {d["dst"] for d in dirs}, doc_folders(dsts)
    assert got == want, f"folders that get a file vs type: dir entries: {sorted(got ^ want)}"
    assert want == WANT_DIRS and len(WANT_DIRS) >= 9 and len(dirs) == len(got), sorted(want)
    for d in dirs:
        assert d.get("packager") == "rpm" and d.get("mode") == "0755" and "src" not in d, d
    print("nfpm.yaml: the executable, the units, sysusers.d / tmpfiles.d, the licences, the "
          f"documentation ({len(DOCS)} pages of docs/, as laid out there), the CAN examples; "
          f"the .rpm owns the {len(WANT_DIRS)} folders of {DOC}; no other package named  OK")


def test_names():
    assert release_guard.release_packages("3.0.0") == [
        "ser2netweb_3.0.0_amd64.deb", "ser2netweb-3.0.0-1.x86_64.rpm",
        "ser2netweb_3.0.0_arm64.deb", "ser2netweb-3.0.0-1.aarch64.rpm"]
    rc = release_guard.release_packages("3.0.0-rc.1")
    assert rc[0] == "ser2netweb_3.0.0-rc.1_amd64.deb" and \
        rc[1] == "ser2netweb-3.0.0-rc.1-1.x86_64.rpm", rc
    assert not any("~" in n for n in rc)
    assert build_packages.package_names("3.0.0")["arm64"] == (
        "ser2netweb_3.0.0_arm64.deb", "ser2netweb-3.0.0-1.aarch64.rpm")
    assert set(build_packages.ARCHES) == {exe.rsplit("-", 1)[1]
                                          for exe in release_guard.PACKAGE_ARCHES}
    for machine, digest in build_packages.NFPM_SHA256.items():
        assert re.fullmatch(r"[0-9a-f]{64}", digest), machine
    print("package file names: Debian's and RPM's own, the version as tagged  OK")


_STUBS = ("systemctl", "systemd-sysusers", "systemd-tmpfiles", "getent", "groupadd",
          "useradd", "mkdir", "chown", "chmod")


def _run_script(name, args, have=(), known=()):
    """Run packaging/<name> with stand-ins for the programs it calls (only those in
    `have`, of systemd's; getent knows the entries in `known`). Returns their calls."""
    with tempfile.TemporaryDirectory() as tmp:
        log = os.path.join(tmp, "calls")
        for prog in _STUBS:
            if prog.startswith("systemd-") and prog not in have:
                continue
            body = f'echo "{prog} $*" >> "{log}"\n'
            if prog == "getent":  # getent passwd|group NAME: found when known
                body += 'case " $KNOWN " in *" $1:$2 "*) exit 0 ;; esac\nexit 2\n'
            with open(os.path.join(tmp, prog), "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\n" + body)
            os.chmod(os.path.join(tmp, prog), 0o755)
        env = {"PATH": tmp, "KNOWN": " ".join(known)}
        p = subprocess.run(["/bin/sh", os.path.join(PKG, name), *args], env=env,
                           capture_output=True, text=True, timeout=30)
        assert p.returncode == 0, (name, args, p.stdout, p.stderr)
        if not os.path.exists(log):
            return []
        with open(log, encoding="utf-8") as fh:
            return [ln for ln in fh.read().splitlines() if not ln.startswith("getent ")]


def test_scripts():
    for name in SCRIPTS:
        text = read(PKG, name)
        assert text.startswith("#!/bin/sh\n"), name
        assert os.access(os.path.join(PKG, name), os.X_OK) or os.name == "nt", name
        for line in text.splitlines():
            code = line.split("#", 1)[0]
            assert not re.search(r"systemctl\b.*\b(enable|start|restart)\b", code) or \
                "try-restart" in code or "disable" in code, (name, line)
    if os.name == "nt" or not os.path.exists("/bin/sh"):
        print("SKIP the package scripts' runs: no /bin/sh here")
        return
    for name in SCRIPTS:
        subprocess.run(["/bin/sh", "-n", os.path.join(PKG, name)], check=True, timeout=30)
    running = os.path.isdir("/run/systemd/system")  # (the scripts check it)
    reload_ = ["systemctl daemon-reload"] if running else []
    restart = (["systemctl try-restart ser2netweb.service ser2netweb-helper.service"]
               if running else [])
    sysusers = ["systemd-sysusers /usr/lib/sysusers.d/ser2netweb.conf",
                "systemd-tmpfiles --create /usr/lib/tmpfiles.d/ser2netweb.conf"]
    by_hand = ["groupadd --system ser2netweb",
               "useradd --system --gid ser2netweb --home-dir /var/lib/ser2netweb "
               "--no-create-home --shell /usr/sbin/nologin --comment ser2netweb "
               "serial-to-network bridge ser2netweb",
               "mkdir -p /var/lib/ser2netweb", "chown ser2netweb:ser2netweb /var/lib/ser2netweb",
               "chmod 0700 /var/lib/ser2netweb"]
    have = ("systemd-sysusers", "systemd-tmpfiles")
    # an install (.deb: configure with no old version; .rpm: 1) and an upgrade (2.9.0; 2)
    for args, upgrade in ((["configure", ""], False), (["configure"], False), (["1"], False),
                          (["configure", "3.0.0"], True), (["2"], True)):
        got = _run_script("postinstall.sh", args, have)
        assert got == sysusers + reload_ + (restart if upgrade else []), (args, got)
    assert _run_script("postinstall.sh", ["configure", ""]) == by_hand + reload_
    kept = _run_script("postinstall.sh", ["2"], known=["passwd:ser2netweb"])
    assert kept == by_hand[2:] + reload_ + restart, kept  # (the account is there already)
    assert _run_script("postinstall.sh", ["1"], known=["group:ser2netweb"])[0].startswith(
        "useradd "), "an existing group is used"
    # removal stops and disables; an upgrade (the old package's scripts) touches nothing
    both = "ser2netweb.service ser2netweb-helper.service"
    stop = ([f"systemctl --no-reload disable --now {both}"] if running else
            [f"systemctl --no-reload disable {both}"])
    for args in (["remove"], ["0"]):
        assert _run_script("preremove.sh", args, have) == stop, args
        assert _run_script("postremove.sh", args, have) == reload_, args
    assert _run_script("postremove.sh", ["purge"], have) == reload_
    for args in (["upgrade", "3.0.1"], ["1"], ["failed-upgrade", "3.0.1"], ["deconfigure"]):
        assert _run_script("preremove.sh", args, have) == [], args
    for args in (["upgrade", "3.0.1"], ["1"], ["abort-install"]):
        assert _run_script("postremove.sh", args, have) == [], args
    print("package scripts: the account and the folder (sysusers / tmpfiles, else useradd / "
          "mkdir), daemon-reload, try-restart on an upgrade, disable --now on a removal; "
          f"never enable or start{'' if running else ' (systemd not running here)'}  OK")


def test_noexec_tmp():
    """/tmp mounted noexec: the postinstall has both services unpack elsewhere."""
    if os.name == "nt" or not all(shutil.which(p) for p in ("sh", "awk", "grep", "head")):
        print("SKIP the scripts with a noexec /tmp: no sh and tools here")
        return
    with tempfile.TemporaryDirectory() as tmp:
        def path(rel):
            return os.path.join(tmp, rel)

        for folder in ("bin", "run", "etc", "cache/ser2netweb/_MEIabc", "cache/other"):
            os.makedirs(path(folder))
        for prog in ("systemctl", "systemd-sysusers", "systemd-tmpfiles"):
            with open(path(f"bin/{prog}"), "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\n")
            os.chmod(path(f"bin/{prog}"), 0o755)

        def run(name, options, *args):
            with open(path("mounts"), "w", encoding="utf-8") as fh:
                fh.write("/dev/sda1 / ext4 rw,relatime 0 0\n"
                         f"tmpfs /tmp tmpfs {options} 0 0\n"
                         "tmpfs /dev/shm tmpfs rw,noexec 0 0\n")
            text = read(PKG, name)   # the same script on scratch paths
            for real, here in (("/proc/self/mounts", "mounts"), ("/run/systemd/system", "run"),
                               ("/etc/systemd/system", "etc"), ("/var/cache", "cache")):
                shown = text.replace(f"TMPDIR={real}", "TMPDIR=@")   # (what the unit is told)
                text = shown.replace(real, path(here)).replace("TMPDIR=@", f"TMPDIR={real}")
            env = dict(os.environ, PATH=path("bin") + os.pathsep + os.environ["PATH"])
            p = subprocess.run(["/bin/sh", "-c", text, name, *args], env=env,
                               capture_output=True, text=True, timeout=30)
            assert p.returncode == 0 and not p.stderr, (name, p.stderr)
            return p.stdout

        def dropins():
            return sorted(os.path.relpath(os.path.join(d, n), path("etc"))
                          for d, _s, names in os.walk(path("etc")) for n in names)

        run("postinstall.sh", "rw,nosuid", "configure", "")
        assert dropins() == [], "a /tmp that runs programs needs nothing"
        said = run("postinstall.sh", "rw,nosuid,nodev,noexec,relatime", "configure", "")
        services = ("ser2netweb", "ser2netweb-helper")
        assert dropins() == sorted(f"{s}.service.d/tmpdir.conf" for s in services), dropins()
        for s in services:
            assert dict(parse(path(f"etc/{s}.service.d/tmpdir.conf"))["Service"]) == {
                "CacheDirectory": s, "CacheDirectoryMode": "0700",
                "Environment": f"TMPDIR=/var/cache/{s}"}, s
            assert f"{s}.service unpacks into" in said, said
        # an upgrade (the old package's postremove, then the new postinstall) keeps them
        run("postremove.sh", "rw,noexec", "upgrade", "9.9.9")
        assert run("postinstall.sh", "rw,noexec", "configure", "3.0.0") == ""
        assert len(dropins()) == 2, dropins()
        # a removal takes them and what was unpacked, nothing else
        run("postremove.sh", "rw,noexec", "remove")
        assert dropins() == [] and os.listdir(path("etc")) == [], dropins()
        assert os.listdir(path("cache")) == ["other"], os.listdir(path("cache"))
        # one ser2netweb-install.sh wrote goes with that script's --uninstall: replaced by the
        # package's own
        os.makedirs(path("etc/ser2netweb.service.d"))
        with open(path("etc/ser2netweb.service.d/tmpdir.conf"), "w", encoding="utf-8") as fh:
            fh.write("# written by ser2netweb-install.sh: /tmp is mounted noexec here, and the "
                     "binary\n[Service]\nEnvironment=TMPDIR=/var/cache/ser2netweb\n")
        run("postinstall.sh", "rw,noexec", "configure", "")
        with open(path("etc/ser2netweb.service.d/tmpdir.conf"), encoding="utf-8") as fh:
            assert fh.readline().startswith("# written by the ser2netweb package")
        run("postremove.sh", "rw,noexec", "remove")
        # the admin's own TMPDIR stays the one in force, through a removal too
        os.makedirs(path("etc/ser2netweb.service.d"))
        with open(path("etc/ser2netweb.service.d/override.conf"), "w", encoding="utf-8") as fh:
            fh.write("[Service]\nEnvironment=TMPDIR=/srv/unpack\n")
        run("postinstall.sh", "rw,noexec", "2")
        assert dropins() == ["ser2netweb-helper.service.d/tmpdir.conf",
                             "ser2netweb.service.d/override.conf"], dropins()
        run("postremove.sh", "rw,noexec", "0")
        assert dropins() == ["ser2netweb.service.d/override.conf"], dropins()
    print("package scripts, /tmp noexec: both services unpack into their cache directory; an "
          "admin's TMPDIR stays; a removal takes the drop-ins away  OK")


def rpm_files(path):
    """The entries of an .rpm, {path: mode}, from its main header (the lead, the signature
    header padded to 8 bytes, then the main header: an index of (tag, type, offset, count)
    and its data; BASENAMES, DIRNAMES, DIRINDEXES and FILEMODES)."""
    with open(path, "rb") as fh:
        data = fh.read()
    pos = 96   # (the lead)
    for header in range(2):
        assert data[pos:pos + 3] == b"\x8e\xad\xe8", f"no rpm header at {pos}"
        count, size = struct.unpack(">II", data[pos + 8:pos + 16])
        index = data[pos + 16:pos + 16 + 16 * count]
        store = data[pos + 16 + 16 * count:pos + 16 + 16 * count + size]
        pos += 16 + 16 * count + size
        if header == 0:
            pos = (pos + 7) & ~7
    tags = {}
    for k in range(count):
        tag, kind, off, n = struct.unpack(">IIII", index[16 * k:16 * k + 16])
        if kind == 8:   # a string array
            tags[tag] = store[off:].split(b"\0")[:n]
        elif kind == 4:   # int32
            tags[tag] = struct.unpack(f">{n}I", store[off:off + 4 * n])
        elif kind == 3:   # int16
            tags[tag] = struct.unpack(f">{n}H", store[off:off + 2 * n])
    names, folders, which, modes = (tags[t] for t in (1117, 1118, 1116, 1030))
    return {(folders[i] + name).decode(): mode for name, i, mode in zip(names, which, modes)}


def test_build_with_nfpm():
    nfpm = os.environ.get("SER2NETWEB_NFPM")
    if not nfpm:
        print("SKIP the packages of a stand-in executable: set SER2NETWEB_NFPM=<nfpm> "
              "(python3 tools/build/build_packages.py fetch-nfpm DIR)")
        return
    version = release_guard.app_version(ROOT)
    with tempfile.TemporaryDirectory() as tmp:
        art = os.path.join(tmp, "artifacts")
        for arch in build_packages.ARCHES:
            for rel, text in ((f"ser2netweb-linux-{arch}/ser2netweb", "#!/bin/sh\n"),
                              (f"meta-linux-{arch}/THIRD-PARTY-LICENSES.txt", "texts\n")):
                os.makedirs(os.path.dirname(os.path.join(art, rel)), exist_ok=True)
                with open(os.path.join(art, rel), "w", encoding="utf-8") as fh:
                    fh.write(text)
        made = build_packages.build(nfpm, art, os.path.join(tmp, "out"))
        assert sorted(map(os.path.basename, made)) == sorted(release_guard.release_packages())
        deb = os.path.join(tmp, "out", f"ser2netweb_{version}_amd64.deb")
        if shutil.which("dpkg-deb"):
            files = {ln.split()[-1].lstrip(".") for ln in subprocess.run(
                ["dpkg-deb", "-c", deb], capture_output=True, text=True, check=True).stdout
                .splitlines() if not ln.startswith("d")}
            want = WANT_FILES | {"/usr/share/doc/ser2netweb/copyright"}
            assert files == want, f"the .deb's files: {sorted(files ^ want)}"
            fields = subprocess.run(["dpkg-deb", "-f", deb], capture_output=True, text=True,
                                    check=True).stdout
            assert f"\nVersion: {version.replace('-', '~')}\n" in fields, fields
            assert "\nDepends: libc6 (>= 2.28)\n" in fields, fields
            for key in ("Provides", "Conflicts", "Replaces", "Breaks"):
                assert f"\n{key}:" not in fields, fields
            print(f"{os.path.basename(deb)}: files, version, Depends  OK")
        else:
            print("SKIP a look inside the .deb: no dpkg-deb here")
        for rpm in (p for p in made if p.endswith(".rpm")):
            entries = rpm_files(rpm)
            files = {p for p, mode in entries.items() if not stat.S_ISDIR(mode)}
            owned = {p: mode for p, mode in entries.items() if stat.S_ISDIR(mode)}
            assert files == WANT_FILES, f"{os.path.basename(rpm)}'s files: {sorted(files ^ WANT_FILES)}"
            assert set(owned) == WANT_DIRS, \
                f"{os.path.basename(rpm)}: folders owned ^ wanted: {sorted(set(owned) ^ WANT_DIRS)}"
            assert all(stat.S_IMODE(m) == 0o755 for m in owned.values()), owned
        print(f"the .rpm's files, and the {len(WANT_DIRS)} folders of {DOC} it owns  OK")
    print("the packages of a stand-in executable, named as release_guard lists them  OK")


if __name__ == "__main__":
    test_unit()
    test_helper_unit()
    test_config()
    test_names()
    test_scripts()
    test_noexec_tmp()
    test_build_with_nfpm()
    print("\nPASS: .deb / .rpm packages")
