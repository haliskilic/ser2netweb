"""The systemd units in systemd/ start on a fresh install and keep the sandbox they promise.

Every unit file there is checked (ser2netweb.service for a source checkout,
ser2netweb-standalone.service for the binary, the per-instance template ser2netweb@.service,
and any other one added later; the privileged helper's, below):
- each writable path the sandbox needs exists when the service starts: a ReadWritePaths=
  entry without '-' that is missing stops the start (status 226/NAMESPACE, again every
  3 s), also of the ExecStartPre=+ lines (systemd applies ReadWritePaths= to them), so it
  is the unit's StateDirectory=, or an ExecStartPre=+ line makes it and the entry has '-';
  and the --data-dir it runs with is writable;
- the service runs as the unprivileged ser2netweb user with NoNewPrivileges and no
  capability; CAP_NET_BIND_SERVICE (ports below 1024) is there to uncomment;
- netlink is allowed, which lists the network interfaces (the bind-IP pickers, the cluster's
  directed broadcasts), AF_CAN (the CAN buses' SocketCAN adapters), and ProcSubset=pid stays;
- a system call the filter denies fails with EPERM instead of killing the process;
- the serial ports stay open to it on every systemd: nothing in the unit names a device or
  sets a device policy (ProtectClock= does, with the clock's device); the filter refuses to
  set the clock without it;
- `systemctl reload` reads config.json again (ExecReload= sends SIGHUP);
- systemd-analyze verify accepts the file, and the template as an instance of it (Linux,
  where systemd-analyze is installed);
- the release attaches the binary's unit;
- the template keeps each instance's data in /var/lib/ser2netweb/<instance> (StateDirectory,
  0700: never the shared code tree or /opt/ser2netweb/data, whatever the instance is called),
  starts with --no-bootstrap (the instances share ./lib), reads an optional
  /etc/ser2netweb/<instance>.env (SER2NETWEB_BIND_IP / SER2NETWEB_PORT) after naming the instance
  by its instance name (SER2NET_NODE_NAME, the old name, which either name in that file
  overrides), and has every hardening line of ser2netweb.service;
- the privileged helper (ser2netweb-helper.service for a source checkout,
  ser2netweb-helper-standalone.service for the binary; CAN interfaces): root with
  CAP_NET_ADMIN as its only capability, the group ser2netweb (its socket's), its socket in
  its RuntimeDirectory /run/ser2netweb (0750) where ser2netweb/helper/ puts it, AF_UNIX and
  AF_NETLINK only, nothing writable, the same sandbox in both but for how it is started
  (python3 -E -s -m ser2netweb.helper from /opt/ser2netweb, which reads no ./lib; the
  binary's `ser2netweb helper`), ordered before ser2netweb.service, enabled by hand
  (`systemctl enable --now ser2netweb-helper`, which its comment says);
- the updater of the binary (ser2netweb-update.path and ser2netweb-update.service, which
  ser2netweb-install.sh installs): the path unit watches request.json in the data folder's
  updates/ and root's note of an update it did not end (beside the binary) and starts the
  service, root's oneshot run of the INSTALLED binary with
  --apply-update; of root's capabilities only the three its work needs, nothing writable
  but the binary's folder and the data folder (as a whole: a subfolder's name is the
  service account's to replace with a link), AF_INET / AF_INET6 / AF_UNIX, the helper's
  hardening, the chown calls allowed, a start limit, and a timeout that covers the wait
  for the new version.
What only a real start shows (the sandbox around a running server) is the CI job
"systemd unit" (tests/systemd_smoke.sh).

Run: python3 tests/packaging/test_systemd_units.py   (stdlib only)
"""
import contextlib
import glob
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
ALL_UNITS = sorted(glob.glob(os.path.join(ROOT, "packaging", "systemd", "*.service")))
HELPERS = [u for u in ALL_UNITS if os.path.basename(u).startswith("ser2netweb-helper")]
UPDATER = os.path.join(ROOT, "packaging", "systemd", "ser2netweb-update.service")
UPDATER_PATH = os.path.join(ROOT, "packaging", "systemd", "ser2netweb-update.path")
# the server's
UNITS = [u for u in ALL_UNITS if u not in HELPERS and not os.path.samefile(u, UPDATER)]


def parse(path: str) -> dict[str, list[tuple[str, str]]]:
    """section -> [(key, value)] in file order (a key may repeat); comments left out."""
    sections: dict[str, list[tuple[str, str]]] = {}
    current = None
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    for line in re.sub(r"\\\n", " ", text).splitlines():
        line = line.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], [])
            continue
        assert current is not None and "=" in line, f"{path}: {line!r}"
        key, value = line.split("=", 1)
        current.append((key.strip(), value.strip()))
    return sections


def values(unit: dict, key: str, section: str = "Service") -> list[str]:
    return [v for k, v in unit.get(section, []) if k == key]


def one(unit: dict, key: str) -> str:
    found = values(unit, key)
    assert len(found) == 1, (key, found)
    return found[0]


def data_dir(unit: dict) -> str:
    m = re.search(r"--data-dir (\S+)", one(unit, "ExecStart"))
    assert m, "ExecStart names no --data-dir"
    return m.group(1)


def test_units_present():
    names = [os.path.basename(u) for u in UNITS]
    assert "ser2netweb.service" in names and "ser2netweb-standalone.service" in names, names
    print(f"units: {', '.join(names)}  OK")


def test_new_names_only():
    """ser2netweb's own names in every directive (ser2net.service, the user ser2net and
    /opt/ser2net, /var/lib/ser2net, /etc/ser2net up to 2.9.x: the classic C ser2net daemon
    has the same unit name and account); only the template's SER2NET_NODE_NAME default
    keeps the old variable name on purpose. The 2.x files are gone."""
    old = re.compile(r"ser2net(?!web)")
    dropins = sorted(glob.glob(os.path.join(ROOT, "packaging", "systemd", "*.service.d", "*.conf")))
    assert [os.path.relpath(d, ROOT).replace(os.sep, "/") for d in dropins] == [
        "packaging/systemd/ser2netweb.service.d/notify.conf"], dropins
    for path in ALL_UNITS + dropins:
        unit, name = parse(path), os.path.basename(path)
        for section, entries in unit.items():
            for key, value in entries:
                if (key, value) == ("Environment", "SER2NET_NODE_NAME=%i"):
                    continue
                assert not old.search(value), f"{name} [{section}] {key}={value}"
    left = [n for n in os.listdir(os.path.join(ROOT, "packaging", "systemd"))
            if n.endswith((".service", ".service.d")) and old.search(n)]
    assert not left, f"a 2.x unit file is left: {left}"
    print(f"{len(ALL_UNITS)} units and the drop-in: ser2netweb's unit names, user and paths only  OK")


def test_writable_paths_exist_at_start():
    for path in UNITS:
        unit, name = parse(path), os.path.basename(path)
        made = " ".join(values(unit, "ExecStartPre"))
        state = ["/var/lib/" + d for v in values(unit, "StateDirectory") for d in v.split()]
        writable = list(state)
        for entry in " ".join(values(unit, "ReadWritePaths")).split():
            path = entry.lstrip("-")
            # made at the start, only when missing, by a line run as root ("+")
            pre = next((p for p in values(unit, "ExecStartPre")
                        if p.startswith("+") and f"test -d {path} ||" in p
                        and re.search(rf"install -d -o ser2netweb -g ser2netweb -m 0700 {path}'$",
                                      p)),
                       None)
            if pre:  # (that line gets ReadWritePaths= too: before it ran, the path is missing)
                assert entry.startswith("-"), \
                    f"{name}: {path} has no '-', so the ExecStartPre=+ line that makes it can't run"
            elif entry.startswith("-"):
                continue  # optional: ignored when missing
            else:
                assert path in state, f"{name}: {path} is not made before the start ({made})"
            writable.append(path)
        assert data_dir(unit) in writable, f"{name}: --data-dir {data_dir(unit)} not writable"
        if values(unit, "StateDirectory"):
            assert one(unit, "StateDirectoryMode") == "0700", name
        assert "strict" == one(unit, "ProtectSystem"), name
        print(f"{name}: writable paths {writable} exist when it starts  OK")


def test_unprivileged():
    for path in UNITS:
        unit, name = parse(path), os.path.basename(path)
        assert one(unit, "User") == "ser2netweb", name
        assert one(unit, "NoNewPrivileges") == "true", name
        assert not values(unit, "AmbientCapabilities"), f"{name}: no capability by default"
        # ports below 1024: offered, commented out (docs/user-guide/service.md: Ports below 1024)
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        for line in ("#AmbientCapabilities=CAP_NET_BIND_SERVICE",
                     "#CapabilityBoundingSet=CAP_NET_BIND_SERVICE"):
            assert re.search(rf"(?m)^{line}$", text), f"{name}: {line}"
        assert one(unit, "Restart") == "on-failure", name
        print(f"{name}: user ser2netweb, NoNewPrivileges, no capabilities (the one for ports "
              "below 1024 offered, commented out)  OK")


def test_interfaces_readable():
    # netlink lists the interfaces (psutil.net_if_addrs: the bind-IP pickers, the cluster's
    # directed broadcasts); ProcSubset=pid stays (it hides /proc/net, which ser2netweb/engine/
    # netinfo.py does without: tests/ops/test_netinfo.py)
    for path in UNITS:
        unit, name = parse(path), os.path.basename(path)
        families = one(unit, "RestrictAddressFamilies").split()
        assert families == ["AF_INET", "AF_INET6", "AF_UNIX", "AF_NETLINK", "AF_CAN"], \
            f"{name}: {families}"
        assert one(unit, "ProcSubset") == "pid", name
        print(f"{name}: AF_NETLINK and AF_CAN allowed, ProcSubset=pid kept  OK")


def test_denied_calls_fail_with_eperm():
    # without SystemCallErrorNumber= a call the filter denies kills the whole process with
    # SIGSYS (status 31/SYS, no traceback) and Restart= repeats that every 3 s
    for path in UNITS:
        unit, name = parse(path), os.path.basename(path)
        assert values(unit, "SystemCallFilter")[:1] == ["@system-service"], name
        assert one(unit, "SystemCallErrorNumber") == "EPERM", name
        print(f"{name}: a denied system call fails with EPERM  OK")


def test_serial_ports_not_closed():
    # DeviceAllow= closes every device it doesn't list, and ProtectClock= implies
    # DeviceAllow=char-rtc (man systemd.exec); PrivateDevices= hides the ports altogether.
    # (DeviceAllow=char-* is no way out: before systemd 240, on RHEL 8, it means the drivers
    # loaded when the service starts, not the one of an adapter plugged in later.)
    for path in UNITS:
        unit, name = parse(path), os.path.basename(path)
        for key in ("ProtectClock", "DeviceAllow", "DevicePolicy", "PrivateDevices"):
            assert not values(unit, key), f"{key}= in {name}: may close the serial ports"
        assert "~@privileged @resources" in values(unit, "SystemCallFilter"), \
            f"{name}: @clock (in @privileged) must stay refused"
        print(f"{name}: no device rule, the clock's calls refused by the filter  OK")
    exe = shutil.which("systemd-analyze")
    if sys.platform.startswith("linux") and exe is not None:
        p = subprocess.run([exe, "syscall-filter", "--no-pager", "@privileged"],
                           capture_output=True, text=True, timeout=60)
        if p.returncode == 0:   # (a container without the filter's list)
            assert "@clock" in p.stdout.split(), p.stdout[:300]


def test_reload():
    for path in UNITS:
        unit, name = parse(path), os.path.basename(path)
        assert one(unit, "ExecReload") == "/bin/kill -HUP $MAINPID", name
        print(f"{name}: systemctl reload sends SIGHUP  OK")


def test_template():
    plain = parse(os.path.join(ROOT, "packaging", "systemd", "ser2netweb.service"))
    tmpl = parse(os.path.join(ROOT, "packaging", "systemd", "ser2netweb@.service"))
    assert set(tmpl) == {"Unit", "Service", "Install"}, set(tmpl)
    svc = dict(tmpl["Service"])
    assert svc["User"] == "ser2netweb" and svc["SupplementaryGroups"] == "dialout"
    assert svc["StateDirectory"] == "ser2netweb/%i" and svc["StateDirectoryMode"] == "0700"
    exec_start = svc["ExecStart"].split()
    assert exec_start[:2] == ["/usr/bin/python3", "/opt/ser2netweb/ser2netweb.py"], exec_start
    assert "--no-bootstrap" in exec_start
    assert exec_start[exec_start.index("--data-dir") + 1] == "/var/lib/ser2netweb/%i", exec_start
    assert "ReadWritePaths" not in svc, "nothing to write but the state directory"
    # the instance's name first, then its own file (which may set another, or none)
    keys = [k for k, _v in tmpl["Service"]]
    assert values(tmpl, "Environment") == ["SER2NET_NODE_NAME=%i"]
    assert values(tmpl, "EnvironmentFile") == ["-/etc/ser2netweb/%i.env"]
    assert keys.index("Environment") < keys.index("EnvironmentFile")
    assert "%i" in dict(tmpl["Unit"])["Description"]
    # every hardening line of ser2netweb.service, the same way (not its paths: the template
    # writes only its StateDirectory, so it has no ReadWritePaths to make first)
    skip = {"ExecStart", "ExecStartPre", "ReadWritePaths", "WorkingDirectory"}
    hardening = [(k, v) for k, v in plain["Service"] if k not in skip]
    missing = [kv for kv in hardening if kv not in tmpl["Service"]]
    assert not missing, missing
    assert tmpl["Install"] == plain["Install"]
    print("ser2netweb@.service: data in /var/lib/ser2netweb/<instance> (0700), --no-bootstrap, "
          "/etc/ser2netweb/<instance>.env, named by the instance, ser2netweb.service's "
          "hardening  OK")


def test_helper_units():
    sys.path.insert(0, ROOT)
    from ser2netweb import helper  # (constants only: the standard library)

    names = sorted(os.path.basename(h) for h in HELPERS)
    assert names == ["ser2netweb-helper-standalone.service", "ser2netweb-helper.service"], names
    run_dir, sock = os.path.split(helper.SOCKET)
    assert run_dir == "/run/ser2netweb" and sock == "helper.sock", helper.SOCKET
    starts = {}
    sandboxes = []
    for path in HELPERS:
        unit, name = parse(path), os.path.basename(path)
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        assert not values(unit, "User"), f"{name}: root (its capability is CAP_NET_ADMIN only)"
        assert one(unit, "Group") == "ser2netweb", name
        assert one(unit, "CapabilityBoundingSet") == "CAP_NET_ADMIN", name
        assert not values(unit, "AmbientCapabilities"), name
        assert one(unit, "RuntimeDirectory") == run_dir.rsplit("/", 1)[1], name
        assert one(unit, "RuntimeDirectoryMode") == "0750", name
        assert one(unit, "RestrictAddressFamilies").split() == ["AF_UNIX", "AF_NETLINK"], name
        for key, want in (("NoNewPrivileges", "true"), ("ProtectSystem", "strict"),
                          ("ProtectHome", "true"), ("PrivateTmp", "true"),
                          ("PrivateDevices", "true"), ("ProtectKernelModules", "true"),
                          ("ProtectKernelTunables", "true"), ("ProtectControlGroups", "true"),
                          ("ProtectProc", "invisible"), ("ProcSubset", "pid"),
                          ("RestrictNamespaces", "true"), ("RestrictSUIDSGID", "true"),
                          ("MemoryDenyWriteExecute", "true"), ("LockPersonality", "true"),
                          ("SystemCallErrorNumber", "EPERM"), ("UMask", "0077"),
                          ("Restart", "on-failure")):
            assert one(unit, key) == want, (name, key)
        assert values(unit, "SystemCallFilter") == ["@system-service", "~@privileged @resources"]
        assert not values(unit, "ReadWritePaths") and not values(unit, "StateDirectory"), name
        assert values(unit, "Before", "Unit") == ["ser2netweb.service"], name
        assert values(unit, "WantedBy", "Install") == ["multi-user.target"], name
        assert "sudo systemctl enable --now ser2netweb-helper" in text, name
        assert helper.SOCKET in text and helper.ALLOW_FILE in text, name
        starts[name] = (one(unit, "ExecStart"), values(unit, "WorkingDirectory"))
        sandboxes.append([(k, v) for k, v in unit["Service"]
                          if k not in ("ExecStart", "WorkingDirectory")])
    assert starts["ser2netweb-helper.service"] == (
        "/usr/bin/python3 -E -s -m ser2netweb.helper", ["/opt/ser2netweb"]), starts
    assert starts["ser2netweb-helper-standalone.service"] == (
        "/usr/local/bin/ser2netweb helper", []), starts
    assert sandboxes[0] == sandboxes[1], "the same sandbox in both"
    print("helper units: root with CAP_NET_ADMIN only, group ser2netweb, /run/ser2netweb "
          "(0750), AF_UNIX + AF_NETLINK, nothing writable, the same sandbox; python3 -E -s "
          "-m ser2netweb.helper / ser2netweb helper; enabled by hand  OK")


def _fallback(exec_start: str, program: str, note: str, data: str) -> None:
    """The updater's ExecStart= run by sh in a scratch folder, its programs stand-ins that
    note how they were run: the binary before runs only when the installed one failed and
    the note is there."""
    sh = shutil.which("sh")
    if sh is None or os.name != "posix":
        return
    assert exec_start.startswith("/bin/sh -c '") and exec_start.endswith("'")
    script = exec_start[len("/bin/sh -c '"):-1].replace("$$", "$")
    assert "'" not in script
    with tempfile.TemporaryDirectory() as tmp:
        stand_in = {program: os.path.join(tmp, "ser2netweb"),
                    note: os.path.join(tmp, ".ser2netweb.update"),
                    data: os.path.join(tmp, "data")}
        for real in sorted(stand_in, key=len, reverse=True):   # (the longest first)
            script = script.replace(real, stand_in[real])
        log = os.path.join(tmp, "log")

        def program_file(path: str, code: str) -> None:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(f'#!/bin/sh\necho "$0 $*" >> {log}\nexit {code}\n')
            os.chmod(path, 0o755)

        def run(main: str, noted: bool, previous: bool) -> tuple[int, str]:
            for name in ("log", ".ser2netweb.update", "ser2netweb.previous"):
                with contextlib.suppress(FileNotFoundError):
                    os.remove(os.path.join(tmp, name))
            program_file(stand_in[program], main)
            if previous:
                program_file(stand_in[program] + ".previous", "7")
            if noted:
                open(stand_in[note], "w").close()
            p = subprocess.run([sh, "-c", script], capture_output=True, text=True, timeout=30)
            with open(log, encoding="utf-8") as fh:
                return p.returncode, fh.read() + p.stdout
        code, said = run("0", noted=True, previous=True)
        assert code == 0 and ".previous" not in said, said
        code, said = run("1", noted=False, previous=True)
        assert code == 1 and ".previous" not in said, said
        code, said = run("1", noted=True, previous=True)
        assert code == 7 and f"ser2netweb.previous --apply-update --data-dir {tmp}/data" \
            in said and "ended with exit code 1" in said, said
        code, said = run("139", noted=True, previous=False)
        assert code == 139 and ".previous" not in said, said
        # another update holds the lock (its note is its own, and it is at work): never
        code, said = run("75", noted=True, previous=True)
        assert code == 75 and ".previous" not in said, said


def test_update_units():
    sys.path.insert(0, ROOT)
    from ser2netweb.updates import install  # (constants only: the standard library)

    assert any(os.path.samefile(u, UPDATER) for u in ALL_UNITS) and os.path.isfile(UPDATER_PATH)
    binary = parse(os.path.join(ROOT, "packaging", "systemd", "ser2netweb-standalone.service"))
    data = data_dir(binary)
    # the path unit: the request in the binary unit's data folder starts the updater, and
    # so does root's note of an update it began and did not end (beside the binary)
    program = one(binary, "ExecStart").split()[0]
    note = posixpath.join(posixpath.dirname(program), f".{posixpath.basename(program)}.update")
    path = parse(UPDATER_PATH)
    assert set(path) == {"Unit", "Path", "Install"}, set(path)
    assert path["Path"] == [
        ("PathExists", f"{data}/{install.UPDATES_DIR}/{install.REQUEST_FILE}"),
        ("PathExists", note),
        ("Unit", "ser2netweb-update.service")], path["Path"]
    assert values(path, "WantedBy", "Install") == ["paths.target"]
    # the updater: root's, once, the installed binary (the same file the service runs)
    unit = parse(UPDATER)
    assert set(unit) == {"Unit", "Service"}, "started by the path unit only: nothing to enable"
    assert not values(unit, "User") and not values(unit, "Group"), "root"
    assert one(unit, "Type") == "oneshot" and not values(unit, "Restart")
    # the installed binary; should it fail while root's note of an update it began is still
    # there, the binary before finishes that update
    run = f"{program} --apply-update --data-dir {data}"
    previous = f"{program}.previous --apply-update --data-dir {data}"
    assert one(unit, "ExecStart") == (
        f"/bin/sh -c '{run} && exit 0; rc=$$?; if [ \"$$rc\" != 75 ] && [ -e {note} ] "
        f"&& [ -f {program}.previous ]; "
        f"then echo \"update: {program} ended with exit code $$rc, and an update it began "
        f"did not end: {program}.previous finishes it\"; exec {previous}; fi; exit $$rc'")
    _fallback(one(unit, "ExecStart"), program, note, data)
    if sys.platform.startswith("linux"):
        from ser2netweb.updates.install import linux

        assert (linux.BINARY, linux.DATA_DIR, linux.NOTE_FILE) == (program, data, note)
        assert linux.BUSY_EXIT == 75, "the exit code the unit's command never hands over"
        assert (linux.UPDATE_PATH_UNIT, linux.UPDATE_SERVICE_UNIT, linux.SERVICE) == (
            os.path.basename(UPDATER_PATH), os.path.basename(UPDATER), "ser2netweb.service")
        assert linux.HELPER == "ser2netweb-helper.service"
        assert linux.UNIT_DIR == "/etc/systemd/system"
    # only the capabilities its work needs, nothing writable but the two folders
    assert one(unit, "CapabilityBoundingSet").split() == [
        "CAP_DAC_OVERRIDE", "CAP_CHOWN", "CAP_FOWNER"]
    assert not values(unit, "AmbientCapabilities")
    assert one(unit, "ReadWritePaths").split() == [os.path.dirname(program), data], \
        "the data folder as a whole: updates/ in it could be a link the service account made"
    assert not values(unit, "StateDirectory") and not values(unit, "RuntimeDirectory")
    assert one(unit, "RestrictAddressFamilies").split() == ["AF_INET", "AF_INET6", "AF_UNIX"]
    helper = parse(HELPERS[0])
    for key in ("NoNewPrivileges", "ProtectSystem", "ProtectHome", "PrivateTmp",
                "PrivateDevices", "ProtectProc", "ProcSubset", "ProtectControlGroups",
                "ProtectKernelTunables", "ProtectKernelModules", "ProtectKernelLogs",
                "ProtectClock", "ProtectHostname", "RestrictNamespaces", "RestrictRealtime",
                "RestrictSUIDSGID", "LockPersonality", "MemoryDenyWriteExecute",
                "SystemCallArchitectures", "SystemCallErrorNumber", "UMask"):
        assert one(unit, key) == one(helper, key), key
    assert one(unit, "ProtectSystem") == "strict" and one(unit, "NoNewPrivileges") == "true"
    # the other units' filter, and the chown calls back (outcome.json goes to the account)
    assert values(unit, "SystemCallFilter") == ["@system-service", "~@privileged @resources",
                                                "@chown"]
    # nothing but the binary's own code runs as root
    assert "SER2NETWEB_LIB_OVERRIDE" in one(unit, "UnsetEnvironment").split()
    assert not values(unit, "Environment") and not values(unit, "EnvironmentFile")
    # the wait for the new version (and a rollback) fits its timeout; a loop is stopped
    minutes = re.fullmatch(r"(\d+)min", one(unit, "TimeoutStartSec"))
    assert minutes and int(minutes.group(1)) * 60 >= 4 * install.HEALTH_TIMEOUT_S
    assert values(unit, "StartLimitBurst", "Unit") and values(unit, "StartLimitIntervalSec",
                                                              "Unit")
    with open(UPDATER, encoding="utf-8") as fh:
        text = fh.read()
    with open(UPDATER_PATH, encoding="utf-8") as fh:
        path_text = fh.read()
    for said in ("journalctl -u ser2netweb-update", "Environment=HTTPS_PROXY=",
                 "/etc/ser2netweb/update-trust.json", f"{program}.previous"):
        assert said in text, said
    for said in ("sudo systemctl disable --now ser2netweb-update.path",
                 "sudo systemctl daemon-reload && sudo systemctl enable --now "
                 "ser2netweb-update.path", "--no-self-update"):
        assert said in path_text, said
    print("updater units: request.json in the data folder starts root's oneshot run of the "
          "installed binary; three capabilities, the binary's folder and the data folder "
          "writable, AF_INET / AF_INET6 / AF_UNIX, the helper's hardening + chown, a start "
          "limit  OK")


def test_binary_unit():
    unit = parse(os.path.join(ROOT, "packaging", "systemd", "ser2netweb-standalone.service"))
    start = one(unit, "ExecStart")
    assert start.startswith("/usr/local/bin/ser2netweb "), start
    assert data_dir(unit) == "/var/lib/ser2netweb", start
    assert "/opt/ser2netweb" not in " ".join(v for _k, v in unit["Service"]), "no source paths"
    with open(os.path.join(ROOT, ".github", "workflows", "release.yml"), encoding="utf-8") as fh:
        release = fh.read()
    assert "cp packaging/systemd/ser2netweb-standalone.service out/ser2netweb-standalone.service" in release
    print("binary unit: /usr/local/bin/ser2netweb, data in /var/lib/ser2netweb, attached to "
          "releases  OK")


def test_systemd_analyze_verify():
    exe = shutil.which("systemd-analyze")
    if not sys.platform.startswith("linux") or exe is None:
        print("SKIP systemd-analyze verify: no systemd-analyze here")
        return
    tmp = tempfile.mkdtemp(prefix="s2n_units_")
    try:
        for path in ALL_UNITS:
            name = os.path.basename(path)
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            # verify wants each program to exist: one this machine lacks (the binary in
            # /usr/local/bin) is checked as /bin/sh, the rest of the line as it is
            for program in set(re.findall(r"(?m)^ExecStart=[-+!@:]*(/\S+)", text)):
                if not os.access(program, os.X_OK):
                    text = text.replace(f"ExecStart={program} ", "ExecStart=/bin/sh ")
            copy = os.path.join(tmp, name)
            with open(copy, "w", encoding="utf-8") as fh:
                fh.write(text)
            p = subprocess.run([exe, "verify", "--man=no", copy], capture_output=True,
                               text=True, timeout=60)
            own = [ln for ln in (p.stdout + p.stderr).splitlines() if name in ln]
            assert p.returncode == 0 and not own, f"{name}: {p.stdout}{p.stderr}"
            print(f"{name}: systemd-analyze verify  OK")
        # the template as systemd runs it: an instance of it, found on the unit path
        env = dict(os.environ, SYSTEMD_UNIT_PATH=tmp + ":")
        # ... and the updater's path unit, which names its service
        shutil.copy(UPDATER_PATH, tmp)
        name = os.path.basename(UPDATER_PATH)
        p = subprocess.run([exe, "verify", "--man=no", os.path.join(tmp, name)], env=env,
                           capture_output=True, text=True, timeout=60)
        own = [ln for ln in (p.stdout + p.stderr).splitlines() if "ser2netweb" in ln]
        assert p.returncode == 0 and not own, f"{name}: {p.stdout}{p.stderr}"
        print(f"{name}: systemd-analyze verify  OK")
        p = subprocess.run([exe, "verify", "--man=no",
                            os.path.join(tmp, "ser2netweb@line1.service")], env=env, capture_output=True, text=True, timeout=60)
        own = [ln for ln in (p.stdout + p.stderr).splitlines() if "ser2netweb" in ln]
        assert p.returncode == 0 and not own, f"ser2netweb@line1.service: {p.stdout}{p.stderr}"
        print("ser2netweb@line1.service (an instance of the template): systemd-analyze verify  OK")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_units_present()
    test_new_names_only()
    test_writable_paths_exist_at_start()
    test_unprivileged()
    test_interfaces_readable()
    test_denied_calls_fail_with_eperm()
    test_serial_ports_not_closed()
    test_reload()
    test_template()
    test_helper_units()
    test_update_units()
    test_binary_unit()
    test_systemd_analyze_verify()
    print("\nPASS: systemd units")
