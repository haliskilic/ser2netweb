"""The command line of ser2netweb: what ser2netweb.py (and ser2net.py, its name up to 2.9.x)
runs once the Python version is known to be new enough.

Responsibilities kept deliberately thin:
  1. Make bundled dependencies importable (offline bootstrap into ./lib; a standalone
     executable and a pip install have theirs already).
  2. Parse CLI args and locate the config/data directory (ser2netweb/layout.py: where it
     is by default for each kind of installation).
  3. Hand off to ser2netweb.runtime, which owns the event loop and orchestration.

The start scripts stay outside the package (a script and a package of the same name side by
side: `import ser2netweb` finds the package), and this module only imports the standard
library until the dependencies are loaded.
"""
import argparse
import contextlib
import os
import sys

from ser2netweb import __version__, envvars, layout
from ser2netweb.optional import LIB_OVERRIDE_ENV

# the source tree (the folder that holds ser2netweb/, bootstrap.py and ./lib), or a frozen
# build's unpacked files (a pip install's site-packages folder: nothing of ours but the
# package, layout.kind() in layout.PIP_KINDS)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FROZEN = getattr(sys, "frozen", False)  # True inside a PyInstaller build


def _app_dir() -> str:
    """Where config/logs live: next to the executable in a frozen build (so they
    survive and aren't written into the temp extraction dir), else the source tree
    (layout.default_data_dir: not for the package's executable, a pip install or the
    winget / Chocolatey executable)."""
    return os.path.dirname(sys.executable) if FROZEN else ROOT


def default_data_dir() -> str:
    """The data directory when neither --data-dir nor --config is given."""
    return layout.default_data_dir(_app_dir())


# the commands main() hands on before the options are parsed (each has its own --help)
COMMANDS_HELP = """commands (each with its own --help: ser2netweb history export --help):
  history verify PATH  check the hash chain of a traffic history
  history export PATH  write a line's traffic history in a download format
  backup decrypt FILE  decrypt a configuration backup an archive destination got"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="ser2netweb",
        description="Serial-to-network bridge with a web config UI.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=COMMANDS_HELP,
    )
    # (with a value only for --make-update-mirror and --update; alone it prints the version,
    # as before)
    p.add_argument("--version", nargs="?", const=True, default=None, metavar="X",
                   help="Print the version and exit. With --make-update-mirror: the release "
                        "to put into DIR (X.Y.Z; default: the latest). With --update: "
                        "install only that release.")
    p.add_argument(
        "--data-dir",
        default=None,  # see below: whether it was given matters to --install-service
        help="Directory for config.json, its backups, the logs and traces (default: data/ "
             "next to ser2netweb.py or the executable (Scoop's: in its persist folder); "
             "/var/lib/ser2netweb for the .deb / .rpm / AUR package's; the data directory of "
             "its service for a distribution's package built from ser2netweb's recipes; the "
             "user's application "
             "data folder for a pip / pipx, winget or Chocolatey install; "
             "$(brew --prefix)/var/ser2netweb for the Homebrew formula's; "
             "/var/snap/ser2netweb/common/data for the snap's as root; here: "
             f"{default_data_dir().replace('%', '%%')}. For --install-service: the data "
             "directory the service already uses, or for a new service from the standalone "
             "exe %%ProgramData%%\\ser2netweb). Give ser2netweb a folder of its own: it makes "
             "it private to the account it runs as.",
    )
    p.add_argument(
        "--config",
        default=None,
        help="Path to config.json (default: <data-dir>/config.json). Its folder is the data "
             "directory then: the backups, logs and traces are kept next to it.",
    )
    p.add_argument(
        "--reconfigure",
        action="store_true",
        help="Re-run the console picker for the admin UI bind IP/port, then start.",
    )
    p.add_argument(
        "--online",
        action="store_true",
        help="Allow the dependency bootstrap to fall back to PyPI if a wheel is missing.",
    )
    p.add_argument(
        "--no-bootstrap",
        action="store_true",
        help="Skip the dependency bootstrap (assume dependencies are already importable).",
    )
    p.add_argument(
        "--about",
        action="store_true",
        help="Print the versions of Python, OpenSSL and the optional components, then exit.",
    )
    p.add_argument(
        "--licenses",
        action="store_true",
        help="Print the licenses of ser2netweb and every bundled third-party component, then exit.",
    )
    svc = p.add_argument_group("Windows service")
    svc.add_argument("--install-service", action="store_true",
                     help="Install ser2netweb as a Windows service (starts at boot, restarts after "
                          "a failure) with this --data-dir, and start it. Needs Administrator.")
    svc.add_argument("--uninstall-service", action="store_true",
                     help="Stop and remove the Windows service. Its data directory is kept "
                          "(config.json, backups, logs, the audit log, traces); the last line "
                          "names it and says what to delete to remove those too.")
    svc.add_argument("--service-name", default="ser2netweb",
                     help="Name of the Windows service (default: ser2netweb, which takes over "
                          "a 2.x service named ser2net); lets several instances with "
                          "different data directories run side by side.")
    svc.add_argument("--allow-unsafe-location", action="store_true",
                     help="Install the service from a source checkout even if a "
                          "non-administrator can modify it (the standalone exe never needs "
                          "this: it installs itself to an admin-only folder).")
    svc.add_argument("--service", action="store_true", help=argparse.SUPPRESS)  # used by the SCM
    p.add_argument(
        "--healthcheck",
        action="store_true",
        help="Exit 0 if this data directory's running instance answers on /healthz, else 1 "
             "(Docker HEALTHCHECK, monitoring).",
    )
    acc = p.add_argument_group("account recovery (works while ser2netweb runs, too)")
    one = acc.add_mutually_exclusive_group()
    one.add_argument("--set-password", metavar="USER",
                     help="Set a new password for the local account USER, sign its "
                          "sessions out and turn its two-factor sign-in off (USER is "
                          "created as an admin if it doesn't exist), then exit. The password "
                          "is asked on the terminal, or read from the first line of stdin.")
    one.add_argument("--sign-out-all", action="store_true",
                     help="End every web UI session (new session key), then exit.")
    upd = p.add_argument_group("updates")
    upd.add_argument("--check-update", action="store_true",
                     help="Look for a newer release now, from the sources of config.json's "
                          "updates (default: GitHub), say what was found and how to update "
                          "this installation, then exit: 0 up to date, 2 a newer release is "
                          "available, 1 the check failed or the release found was refused. "
                          "Also while ser2netweb runs, and with updates switched off.")
    upd.add_argument("--make-update-mirror", metavar="DIR",
                     help="Fill DIR with the latest release from GitHub (or --version X): its "
                          "update-manifest.json, SHA256SUMS and installable files, each "
                          "checked against the checksums and GitHub's attestations, then "
                          "exit. Other nodes take their updates from that folder (or a web "
                          "server that serves it): Settings -> Updates -> Sources.")
    upd.add_argument("--update", action="store_true",
                     help="Look for a newer release as --check-update does, download and "
                          "verify this installation's file and install it, where this kind "
                          "of installation installs an update by itself (the Windows exe "
                          "and service, the Linux binary, a pip environment; elsewhere the "
                          "command for it is shown), then exit: 0 installed or up to date, "
                          "1 not installed. It asks before it installs; root runs it for "
                          "the Linux binary that ser2netweb-install.sh installed.")
    upd.add_argument("--from", dest="update_from", metavar="DIR",
                     help="With --update: take the release from the folder DIR (one that "
                          "--make-update-mirror filled) instead of config.json's sources.")
    upd.add_argument("--yes", action="store_true",
                     help="With --update: install without asking. A release that could not "
                          "be verified completely is installed only when --version names "
                          "it too.")
    # (an update's own installer process: ser2netweb/updates/install/)
    upd.add_argument("--apply-update", action="store_true", help=argparse.SUPPRESS)
    run = p.add_argument_group("a running ser2netweb")
    run.add_argument("--reload", action="store_true",
                     help="Have the ser2netweb running with this data directory read config.json "
                          "again and apply it without a restart (mappings that didn't change "
                          "keep running with their clients), then exit. On Linux/macOS "
                          "SIGHUP does the same (systemctl reload ser2netweb).")
    args = p.parse_args(argv)
    if args.version is not None and not (args.make_update_mirror or args.update):
        if args.version is not True:
            p.error("--version X goes with --make-update-mirror or --update")
        print(f"ser2netweb {__version__}")
        p.exit()
    if args.make_update_mirror and args.version is True:
        p.error("--make-update-mirror: --version needs the release, X.Y.Z")
    if args.update and args.version is True:
        p.error("--update: --version needs the release, X.Y.Z")
    if args.update and args.make_update_mirror:
        p.error("--update can't be combined with --make-update-mirror")
    if (args.update_from is not None or args.yes) and not args.update:
        p.error("--from DIR and --yes go with --update")
    if args.reload and (args.set_password is not None or args.sign_out_all):
        p.error("--reload can't be combined with --set-password or --sign-out-all")
    args.data_dir_given = args.data_dir is not None
    if args.data_dir is None:
        args.data_dir = default_data_dir()
    return args


def apply_lib_override() -> None:
    """SER2NETWEB_LIB_OVERRIDE=<dir> (or SER2NET_LIB_OVERRIDE, its 2.9.x name): import Python
    modules from <dir> before the bundled ones. The standalone executable keeps the
    LGPL-licensed ldap3 and python-can (`can`) as plain source files
    for this, so they can be replaced by other (e.g. modified) versions without
    rebuilding ser2netweb. Only an explicitly set variable is honoured — a directory is
    never picked up just because it exists next to the executable."""
    d = envvars.text(LIB_OVERRIDE_ENV)
    if d:
        if not os.path.isdir(d):
            raise SystemExit(f"{envvars.source(LIB_OVERRIDE_ENV)}: not a directory: {d}")
        sys.path.insert(0, os.path.abspath(d))


def _write_utf8(text: str) -> None:
    # bytes, so a legacy console code page (Windows cp1252) can't fail on a character
    sys.stdout.flush()
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.buffer.flush()


def _say_line(line: str) -> None:
    """A line of --install-service / --uninstall-service: what is said about a step never
    makes the step fail (a captured output whose reader is gone)."""
    with contextlib.suppress(OSError, ValueError):
        _write_utf8(line + "\n")


def print_licenses() -> int:
    bundled = os.path.join(getattr(sys, "_MEIPASS", ""), "THIRD-PARTY-LICENSES.txt")
    if FROZEN and os.path.isfile(bundled):
        with open(bundled, encoding="utf-8") as fh:
            _write_utf8(fh.read())
        return 0
    # an executable built without the license file has no THIRD-PARTY-NOTICES.md next to
    # it either (ROOT is its temporary unpack folder): name this version's copy online; a
    # pip install has it with the licence files of its .dist-info
    online = f"https://github.com/haliskilic/ser2netweb/blob/v{__version__}/THIRD-PARTY-NOTICES.md"
    if FROZEN:
        notices = online
    elif layout.kind() in layout.PIP_KINDS:
        folder = layout.licence_dir()
        notices = os.path.join(folder, "THIRD-PARTY-NOTICES.md") if folder else online
    else:
        notices = os.path.join(ROOT, "THIRD-PARTY-NOTICES.md")
    _write_utf8(
        f"ser2netweb {__version__} is licensed under the GNU AGPL-3.0-only (LICENSE) or a "
        f"commercial license (COMMERCIAL_LICENSE.md).\nThird-party components: {notices}\n")
    return 0


def system_ca_certificates(frozen: bool | None = None, platform: str = sys.platform,
                           environ=None) -> str | None:
    """The system's CA certificates for the requests --check-update and --make-update-mirror
    make from a standalone Linux binary, as the server gets them at its start
    (standalone.prepare): the bundle SSL_CERT_FILE was set to, None when nothing was set
    (not that binary, the admin's own SSL_CERT_FILE / SSL_CERT_DIR, no bundle found)."""
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if not frozen or not platform.startswith("linux"):
        return None
    from ser2netweb import standalone

    return standalone.use_system_ca_bundle(environ)


def check_update(config_path: str, *, api: str | None = None, site: str | None = None) -> int:
    """--check-update: one check with config.json's update settings (read only; nothing is
    written, the running server's state file neither), what it found and how to update this
    installation. Exit code: 0 up to date, 2 a newer release, 1 a failed or refused check.
    `api` / `site`: GitHub's addresses (tests)."""
    import json

    from ser2netweb.config import AppConfig, ConfigError
    from ser2netweb.updates import REPO, check, howto

    try:
        with open(config_path, encoding="utf-8-sig") as fh:
            raw = json.load(fh)
        cfg = AppConfig.from_dict(raw if isinstance(raw, dict) else {})
    except FileNotFoundError:
        cfg = AppConfig()
    except (OSError, ValueError, ConfigError) as e:
        print(f"ser2netweb: {config_path} can't be read: {e}", file=sys.stderr)
        return 1
    s = cfg.updates
    lines = [f"ser2netweb {__version__} ({layout.label()})",
             f"updates: mode {s.mode}, sources: "
             + (", ".join(x.label() for x in s.sources) or "none")]
    lines += [f"  note: {n}" for n in cfg.load_notes if n.startswith("updates")]
    if not s.active:
        lines.append("  (the mode is off: the running ser2netweb checks nothing by itself)")
    kind = howto.install_kind()
    service = _service_of_this_exe("ser2netweb")
    result = check.run_check(s, __version__, howto.asset_key(kind), check.Cache(),
                             api=api, site=site)
    state, latest = result["state"], result.get("latest") or {}
    version = latest.get("version", "")
    source = (result.get("source") or {}).get("kind", "")
    lines.append({
        "current": f"up to date: {__version__} is the latest release"
                   + (f" ({source})" if source else ""),
        "available": f"ser2netweb {version} is available ({latest.get('kind')} release, "
                     f"{latest.get('date')}, from {source})",
        "unverified": f"ser2netweb {version} is available ({latest.get('kind')} release, "
                      f"from {source}), but it could not be verified completely",
        "rejected": f"ser2netweb {version} was found ({source}), but its files don't match: "
                    "it is not offered",
    }.get(state, "the check failed: no update source answered"))
    for entry in result.get("sources") or []:
        if entry.get("state") != "answered":
            lines.append(f"  {entry.get('kind')} {entry.get('where', '')}".rstrip()
                         + f": {entry.get('error') or entry.get('state')}")
    for name, value in (result.get("verification") or {}).items():
        lines.append(f"  verification: {name} {value}")
    for p in result.get("problems") or []:
        lines.append("  ! " + check.problem_text(p["code"], p["args"]))
    if state in ("available", "unverified"):
        how = howto.howto(version, kind, service_name=service)
        lines.append(f"release notes: https://github.com/{REPO}/releases/tag/v{version}")
        lines.append(f"to update this installation ({how.label}): " + " ".join(how.steps))
        lines += [f"  {c}" for c in how.commands]
    _write_utf8("\n".join(lines) + "\n")
    return {"current": 0, "available": 2, "unverified": 2}.get(state, 1)


def make_update_mirror(folder: str, version: object, *, api: str | None = None,
                       site: str | None = None) -> int:
    """--make-update-mirror DIR [--version X] (ser2netweb/updates/mirror.py)."""
    from ser2netweb.updates.mirror import MirrorError, make_mirror

    try:
        make_mirror(folder, version if isinstance(version, str) else None,
                    say=lambda line: _write_utf8(line + "\n"), api=api, site=site)
    except MirrorError as e:
        print(f"ser2netweb: --make-update-mirror: {e}", file=sys.stderr)
        return 1
    return 0


# the audit log's user column for what the command line did (accounts.ACTOR)
UPDATE_ACTOR = "(command line)"
# how long --update waits for an installer that restarts ser2netweb to say how it ended:
# the stop (winservice.STOP_TIMEOUT_S at most) and start (START_TIMEOUT_S) of the service
# around the new version's HEALTH_TIMEOUT_S
UPDATE_OUTCOME_EXTRA_S = 300.0


def _other_owner(folder: str) -> os.stat_result | None:
    """The os.stat() of `folder` when this process is root and the folder is another
    account's; else (not root, on Windows, root's own folder, none there) None."""
    if sys.platform == "win32":
        return None
    try:
        owner = os.stat(folder) if os.geteuid() == 0 else None
    except OSError:
        return None
    return owner if owner is not None and owner.st_uid != 0 else None


@contextlib.contextmanager
def _as_owner_of(folder: str):
    """Inside the block root acts as the account `folder` belongs to (its effective user
    and group): what is written there is that account's, as the running ser2netweb needs
    it, and a link planted in the folder leads root nowhere that account could not go.
    Not root, on Windows, or root's own folder: nothing changes."""
    st = _other_owner(folder)
    if sys.platform == "win32" or st is None:
        yield
        return
    groups = os.getgroups()
    os.setgroups([])
    os.setegid(st.st_gid)
    os.seteuid(st.st_uid)
    try:
        yield
    finally:
        os.seteuid(0)
        os.setegid(0)
        os.setgroups(groups)


def _root_installer():
    """How root installs a release into the system ser2netweb-install.sh set up: the Linux
    installer's install_release (ser2netweb/updates/install/linux.py), when this process
    is root running that system's binary; else None."""
    import posixpath

    from ser2netweb.updates import howto

    if not sys.platform.startswith("linux"):
        return None
    if not FROZEN or os.geteuid() != 0 or \
            posixpath.normpath(sys.executable) != howto.INSTALL_SCRIPT_EXECUTABLE:
        return None
    try:
        from ser2netweb.updates.install import linux
    except ImportError:
        return None
    return getattr(linux, "install_release", None)


def _stage_for_owner(data_dir: str, own: str, settings, asset_key: str | None, **kw) -> dict:
    """stage.stage() for root in another account's data folder; returns the staged.json.
    The sources are asked and the file is fetched as root, into `own` (a folder of root's):
    that account may be unable to read what this needs (the files the standalone binary
    unpacked, a --from folder, the CA certificates). Only what is done in the data folder
    is done as its owner. Raises StageError; the caller holds install.locked()."""
    import shutil

    from ser2netweb.updates import MANIFEST, SUMS, check, install, stage

    # a release staged there before isn't fetched again (stage() checks its SHA-256)
    with contextlib.suppress(OSError, install.InstallError):
        with _as_owner_of(data_dir):
            before = stage.read_staged(data_dir)
            src = open(stage.staged_file(data_dir, before), "rb") if before else None
        if before and src is not None:
            with src:
                os.makedirs(install.staged_dir(own, before["version"]), mode=0o700)
                with open(stage.staged_file(own, before), "xb") as dest:
                    shutil.copyfileobj(src, dest)
    try:
        staged, _result = stage.stage(own, settings, __version__, asset_key, check.Cache(), **kw)
    except stage.StageError as e:
        if e.code == "rejected":   # (as stage() does: it is not to be installed)
            with _as_owner_of(data_dir):
                stage.remove_staged(data_dir)
        raise
    version = staged["version"]
    try:
        files = {}
        for name in (staged["asset"]["name"], MANIFEST, SUMS, install.STAGED_FILE):
            with open(os.path.join(install.staged_dir(own, version), name), "rb") as fh:
                files[name] = fh.read()
        with _as_owner_of(data_dir):
            folder = install.staged_dir(data_dir, version)
            stage.remove_staged(data_dir, keep=version)
            if os.path.islink(folder):
                os.remove(folder)
            os.makedirs(folder, mode=0o700, exist_ok=True)
            for name, data in files.items():   # (staged.json last)
                stage._write(os.path.join(folder, name), data)
    except OSError as e:
        raise stage.StageError("io", f"ser2netweb {version} could not be kept in the data "
                               f"folder: {e.strerror or e}") from None
    return staged


def _roots_updates_folder(data_dir: str) -> str:
    """What to do when <data>/updates, or what an update needs in it, is root's in another
    account's data folder (an --update run as root up to 3.12.0 made it so): that account,
    which ser2netweb runs as, can't use it. "" when it is not so."""
    from ser2netweb.updates import install

    owner = _other_owner(data_dir)
    if owner is None:
        return ""
    folder = install.updates_dir(data_dir)
    staged = os.path.join(folder, install.STAGED_DIR)
    paths = [folder, staged] + [os.path.join(folder, name)
                                for name in (install.LOCK_FILE, install.PENDING_FILE)]
    with contextlib.suppress(OSError):
        if not os.path.islink(folder) and not os.path.islink(staged):
            paths += [os.path.join(staged, name) for name in sorted(os.listdir(staged))]
    for path in paths:
        with contextlib.suppress(OSError):
            if os.lstat(path).st_uid == 0:
                return (f"{path} belongs to root, so the account of the data folder can't use "
                        f"it: run chown -R {owner.st_uid}:{owner.st_gid} '{folder}', then "
                        "this again")
    return ""


def _service_of_this_exe(name: str) -> str:
    """The Windows service whose exe (the copy --install-service keeps) this process is,
    so that its update goes through the service's installer; else "". It is `name`
    (--service-name) when that one's exe runs; else, as every service's exe has its name
    (line2.exe), the one the exe is named after, when it is registered to run it."""
    if sys.platform != "win32" or not FROZEN:
        return ""
    from ser2netweb import winservice

    def runs(service: str) -> bool:
        return mine == os.path.normcase(os.path.abspath(
            winservice.installed_exe_path(winservice.check_name(service))))

    mine = os.path.normcase(os.path.abspath(sys.executable))
    try:
        if runs(name):
            return name
        own = os.path.splitext(os.path.basename(sys.executable))[0]
        if not runs(own):
            own = winservice.DEFAULT_NAME
        if runs(own):
            registered = winservice.registration(own)
            if os.path.normcase(os.path.abspath(registered["executable"])) == mine:
                return own
    except winservice.ServiceError:
        pass
    return ""


def _update_ended(data_dir: str, request_id: str) -> dict | None:
    """How the installer's work on the request ended (its outcome.json), None while it is
    under way. The new version removes the update's files as soon as it has read that
    file, maybe before this process looks: update-state.json then still says it."""
    from ser2netweb.updates import install, service

    handed_over = install.read_pending(data_dir) is not None   # (before the outcome is read)
    outcome = install.read_outcome(data_dir, request_id)
    if outcome is not None or handed_over:
        return outcome
    last = service.load_state(os.path.join(data_dir, service.STATE_FILE)).get("last")
    if isinstance(last, dict) and last.get("id") == request_id \
            and last.get("state") in install.OUTCOMES:
        return last
    return None


def _asked(question: str, stdin) -> str | None:
    """The answer typed to `question`; None at the end of the input: nobody is there
    (Windows calls NUL a terminal, the input of a scheduled task)."""
    _write_utf8(question)
    answer = stdin.readline() if stdin is not None else ""
    return answer.strip() if answer else None


def update(config_path: str, *, version: str | None = None, source_dir: str | None = None,
           yes: bool = False, service_name: str = "", api: str | None = None,
           site: str | None = None, stdin=None, direct=None) -> int:
    """--update [--version X] [--from DIR] [--yes]: check, download and verify this
    installation's file, and install it with the rules the web UI's "Install" has: never
    the same or an older version, a pre-release or a release whose files don't agree; one
    that could not be verified completely only with an approval (typed, or --yes together
    with --version X); one update at a time. Where the installation can't install an
    update by itself, the command for it is printed. An installer that restarts ser2netweb
    is waited for, and its outcome printed; else the new version runs from the next start
    of ser2netweb. What ran before is not known here, so the new version's check of itself
    is that it starts. Exit code: 0 installed, or nothing newer; 1 not installed.
    `api` / `site`: GitHub's addresses, `stdin`: where answers are read, `direct`: root's
    installer (tests)."""
    import dataclasses
    import json
    import tempfile
    import time
    import types

    from ser2netweb import datalock
    from ser2netweb.config import AppConfig, ConfigError, ConfigStore, UpdateSource
    from ser2netweb.updates import REPO, check, howto, install, stage

    def say(line: str) -> None:
        _write_utf8(line + "\n")

    def fail(line: str) -> int:
        print(f"ser2netweb: --update: {line}", file=sys.stderr)
        return 1

    stdin = sys.stdin if stdin is None else stdin
    data_dir = os.path.dirname(os.path.abspath(config_path))
    try:
        with open(config_path, encoding="utf-8-sig") as fh:
            raw = json.load(fh)
        cfg = AppConfig.from_dict(raw if isinstance(raw, dict) else {})
    except FileNotFoundError:
        cfg = AppConfig()
    except (OSError, ValueError, ConfigError) as e:
        return fail(f"{config_path} can't be read: {e}")
    settings = cfg.updates
    if source_dir is not None:
        folder = os.path.abspath(source_dir)
        if not os.path.isdir(folder):
            return fail(f"{folder} is not a folder")
        settings = dataclasses.replace(settings, sources=[UpdateSource("folder", path=folder)])
    kind = howto.install_kind()
    if version == __version__:
        say(f"up to date: ser2netweb {version} is installed already")
        return 0
    root_install = _root_installer() if direct is None else direct
    service = _service_of_this_exe(service_name)
    installer = install.installer_for(types.SimpleNamespace(service_name=service,
                                                            data_dir=data_dir))
    say(f"ser2netweb {__version__} ({layout.label()}), update sources: "
        + (", ".join(x.label() for x in settings.sources) or "none"))
    if root_install is None:
        ok, why = installer.available()
        if not ok:
            say("this installation does not install an update by itself"
                + (f": {why}" if installer.kind else f" ({howto.howto(__version__, kind).label})")
                + ". ser2netweb --check-update says how it is updated.")
            return 1
    pending = install.read_pending(data_dir)
    if pending is not None and not install.stale(pending):
        return fail(f"an update to {pending['to']} is under way already")

    # ---- download and verify (root, for the system's binary and in another account's data
    # folder: into a folder of its own first) ----
    direct_root = root_install is not None
    for_owner = not direct_root and _other_owner(data_dir) is not None
    own = tempfile.TemporaryDirectory(prefix="ser2netweb-update-") \
        if direct_root or for_owner else None
    stage_dir = own.name if own is not None and direct_root else data_dir
    asset_key = howto.asset_key(kind)
    try:
        if for_owner and (why := _roots_updates_folder(data_dir)):
            return fail(why)
        try:
            with contextlib.ExitStack() as held:
                with _as_owner_of(data_dir) if for_owner else contextlib.nullcontext():
                    held.enter_context(install.locked(stage_dir))
                if own is not None and for_owner:
                    staged = _stage_for_owner(data_dir, own.name, settings, asset_key,
                                              version=version, api=api, site=site, say=say)
                else:
                    staged, _result = stage.stage(
                        stage_dir, settings, __version__, asset_key, check.Cache(),
                        version=version, api=api, site=site, say=say)
        except stage.StageError as e:
            if e.code == "current" and not version:
                say(f"up to date: {e}")
                return 0
            return fail(str(e))
        except install.InstallError as e:
            return fail(str(e))
        new = staged["version"]
        say(f"release notes: https://github.com/{REPO}/releases/tag/v{new}")

        # ---- the approval of an unverified release, the question ----
        by = UPDATE_ACTOR
        interactive = bool(getattr(stdin, "isatty", lambda: False)())
        unasked = "this asks before it installs: run it on a terminal, or with --yes"
        unapproved = (f"{new} is installed only with an approval: give --version {new} "
                      "together with --yes, or answer the question on a terminal")
        if staged["state"] == stage.UNVERIFIED:
            how = ", ".join(f"{k} {v}" for k, v in sorted(staged["verification"].items()))
            say(f"ser2netweb {new} from {staged['source']['kind']} could not be verified "
                f"completely ({how}).")
            if yes and version == new:
                pass   # (named and confirmed on the command line)
            elif yes or not interactive:
                return fail(unapproved)
            else:
                answer = _asked(f"Type {new} to approve installing it all the same: ", stdin)
                if answer != new:
                    return fail(unapproved if answer is None
                                else "not approved: nothing was installed")
            if not direct_root:
                try:
                    with _as_owner_of(data_dir):
                        staged = stage.approve(data_dir, staged, by)
                except OSError as e:
                    return fail(f"the approval could not be kept: {e}")
        elif not yes:
            if not interactive:
                return fail(unasked)
            running = datalock.holder(data_dir)
            note = (f" ser2netweb runs with this data directory (process {running}): its "
                    "clients are disconnected when it restarts." if running else "")
            answer = _asked(f"Install ser2netweb {new} over {__version__} now?{note} [y/N] ",
                            stdin)
            if answer is None:
                return fail(unasked)
            if answer.lower() not in ("y", "yes"):
                return fail("nothing was installed")

        # ---- the backup, the hand-over, the installer ----
        from ser2netweb.state import write_audit_record

        def audit(action: str, detail: str) -> None:
            with _as_owner_of(data_dir):
                write_audit_record(os.path.join(data_dir, "audit.log"), "local", action,
                                   detail, by, max_age_s=cfg.log_max_age_days * 86400)

        with _as_owner_of(data_dir):
            if os.path.isfile(config_path):
                kept = ConfigStore(config_path).backup_current(author={  # (see updates/service.py)
                    "user": "", "via": "file", "ip": "", "what": "kept before an update"})
                if kept:
                    say(f"config.json is kept as backups/{kept}")
        if staged["state"] == stage.UNVERIFIED:
            audit("update_approve", f"{new} from {staged['source']['kind']}, not verified")
        if root_install is not None:
            request = install.new_request(new, staged["asset"], by, running=__version__)
            with _as_owner_of(data_dir):
                os.makedirs(install.updates_dir(data_dir), mode=0o700, exist_ok=True)
                for name in (install.REQUEST_FILE, install.RESULT_FILE, install.OUTCOME_FILE):
                    install.remove(install.file_path(data_dir, name))
                install.write_json(install.file_path(data_dir, install.PENDING_FILE),
                                   install.new_pending(request, install.LINUX_SYSTEMD, {}))
            audit("update_install", f"{__version__} → {new} ({install.LINUX_SYSTEMD}, "
                  f"request {request['id']})")
            code = int(root_install(data_dir, new, stage.staged_file(stage_dir, staged),
                                    request_id=request["id"], say=say))
            outcome = install.read_outcome(data_dir, request["id"])
            if code != 0 and (outcome is None or outcome["state"] == install.FAILED) \
                    and datalock.holder(data_dir) is None:
                # nothing was changed, and no ser2netweb runs that would deal with these
                with _as_owner_of(data_dir):
                    install.clean_up(data_dir)
            say(f"ser2netweb {new} is installed and runs" if code == 0 else
                f"ser2netweb {new} was not installed"
                + (f": {outcome['detail']}" if outcome and outcome.get("detail") else ""))
            return 0 if code == 0 else 1
        try:
            with _as_owner_of(data_dir), install.locked(data_dir):
                stage.verify_staged(data_dir, staged)
                request = install.hand_over(data_dir, staged, installer.kind, by,
                                            running=__version__, service=service)
        except (stage.StageError, install.InstallError, OSError) as e:
            return fail(str(e))
        audit("update_install", f"{__version__} → {new} ({installer.kind}, request "
              f"{request['id']})")
        if hasattr(installer, "as_owner"):
            # (pip: what it keeps in the data folder is written as the folder's owner, as
            # everything else there; pip itself runs as whoever runs this)
            installer.as_owner = lambda: _as_owner_of(data_dir)
        try:
            installer.begin(data_dir, request)
        except Exception as e:  # InstallError, or an installer's fault: nothing was changed
            why = str(e) if isinstance(e, install.InstallError) else f"{type(e).__name__}: {e}"
            with _as_owner_of(data_dir):
                if datalock.holder(data_dir) is None:
                    install.clean_up(data_dir)
                else:   # the ser2netweb that runs reports it, and removes the files
                    install.write_json(install.file_path(data_dir, install.OUTCOME_FILE),
                                       install.new_outcome(request, install.FAILED, why))
            if datalock.holder(data_dir) is None:
                audit("update_failed", f"{__version__} → {new}: failed: {why} (request "
                      f"{request['id']})")
            return fail(f"ser2netweb {new} was not installed: {why}")
        for line in getattr(installer, "notes", None) or []:   # (pip: the way back)
            say(line)
        if not installer.restarts:
            running = datalock.holder(data_dir)
            say(f"ser2netweb {new} is in place"
                + (f": restart ser2netweb (process {running}) to run it; until then, parts of "
                   "it that were not used yet may not work" if running else
                   "; it runs from the next start of ser2netweb")
                + " (the new version checks itself when it starts).")
            return 0
        say(f"the installer restarts ser2netweb with {new} and waits for it to run (up to "
            f"{(install.HEALTH_TIMEOUT_S + UPDATE_OUTCOME_EXTRA_S) / 60:.0f} minutes) ...")
        end = time.monotonic() + install.HEALTH_TIMEOUT_S + UPDATE_OUTCOME_EXTRA_S
        outcome = None
        while outcome is None and time.monotonic() < end:
            time.sleep(1.0)
            outcome = _update_ended(data_dir, request["id"])
        if outcome is None:
            return fail("the installer has not said how it ended: see all.log and the "
                        f"files in {install.updates_dir(data_dir)}")
        if outcome["state"] == install.INSTALLED:
            say(f"ser2netweb {new} is installed and runs")
            return 0
        return fail(f"ser2netweb {new} was not installed ({outcome['state']}): "
                    f"{outcome.get('detail') or 'the installer gave no reason'}")
    finally:
        if own is not None:
            own.cleanup()


# what --about writes for the folders it shortens (a bug report shows which copy of a
# package is loaded, not the account name in the path)
_ROOT_LABELS = {"<override>": LIB_OVERRIDE_ENV, "<bundle>": "the executable's files",
                "<ser2netweb>": "ser2netweb's folder", "<python>": "the Python installation",
                "~": "the home folder"}


def _known_roots(env=None) -> list[tuple[str, str]]:
    """(label, folder) of the folders --about writes as a short label (_ROOT_LABELS)."""
    # (a pip install's ROOT is the site-packages folder every package is in: there, only
    # the package's own folder is ser2netweb's)
    own = layout.PACKAGE_DIR if layout.kind() in layout.PIP_KINDS else ROOT
    roots = [("<override>", envvars.text(LIB_OVERRIDE_ENV, env)),
             ("<bundle>", getattr(sys, "_MEIPASS", "") or ""),
             ("<ser2netweb>", own), ("<python>", sys.prefix),
             ("~", os.path.expanduser("~"))]
    out = []
    for label, folder in roots:
        folder = os.path.abspath(folder) if folder and folder != "~" else ""
        if folder and os.path.dirname(folder) != folder:  # never a whole drive or "/"
            out.append((label, folder))
    return out


def _where(path: str, roots: list[tuple[str, str]]) -> str:
    """`path` with the most specific of `roots` that holds it written as its label
    (compared as the OS does: letter case aside on Windows), else as it is."""
    full = os.path.abspath(path)
    best: tuple[str, str] | None = None
    for label, root in roots:
        try:
            inside = (os.path.commonpath([os.path.normcase(full), os.path.normcase(root)])
                      == os.path.normcase(root))
        except ValueError:  # another drive, or one relative and one absolute
            continue
        if inside and (best is None or len(root) > len(best[1])):
            best = (label, root)
    if best is None:
        return full
    rest = full[len(best[1]):].lstrip("\\/")
    return best[0] + (os.sep + rest if rest else "")


def print_about() -> int:
    import platform
    import ssl
    from importlib import metadata

    from ser2netweb import optional

    roots, used = _known_roots(), set()
    lines = [f"ser2netweb {__version__}",
             f"Python {platform.python_version()} ({platform.python_implementation()}), "
             f"{ssl.OPENSSL_VERSION}",
             f"Platform: {platform.platform()} ({platform.machine()})",
             f"Build: {layout.label()}"]
    components = (("pyserial", "serial"), ("pyserial-asyncio-fast", "serial_asyncio_fast"),
                  ("starlette", "starlette"), ("uvicorn", "uvicorn"), ("anyio", "anyio"),
                  ("psutil", "psutil"), ("paho-mqtt", "paho.mqtt"), ("ldap3", "ldap3"), ("pyasn1", "pyasn1"),
                  ("authlib", "authlib"), ("cryptography", "cryptography"),
                  ("python-can", "can"), ("cantools", "cantools"),
                  # the archive destinations' (SFTP; bcrypt: its keys with a passphrase; SMB)
                  ("asyncssh", "asyncssh"), ("bcrypt", "bcrypt"), ("smbprotocol", "smbprotocol"))
    width = max(len(dist) for dist, _module in components)
    for dist, module in components:
        mod, problem = optional.load(module, dist, module)
        if problem is not None:
            # "not installed" only when it really isn't; else the error importing it raised
            lines.append(f"  {dist:{width}} " + ("not installed" if problem.missing else
                                                 f"failed to import: {problem.error}")
                         # (serial ports then use ser2netweb's copy of its transport)
                         + (" (its transport is built in)" if problem.missing and
                            dist == "pyserial-asyncio-fast" else ""))
            continue
        version = getattr(mod, "__version__", None)
        if not isinstance(version, str):
            try:
                version = metadata.version(dist)
            except metadata.PackageNotFoundError:
                version = "?"
        where = os.path.dirname(getattr(mod, "__file__", "") or "")
        if where:
            where = _where(where, roots)
            used.add(where.split(os.sep, 1)[0])
        lines.append(f"  {dist:{width}} {version}  ({where})")
    labels = dict(_ROOT_LABELS, **{"<override>": envvars.source(LIB_OVERRIDE_ENV)})
    legend = [f"{label} = {text}" for label, text in labels.items() if label in used]
    if legend:
        lines.append(f"  ({', '.join(legend)})")
    _write_utf8("\n".join(lines) + "\n")
    return 0


# what a server started with the old script name logs once (start-up notes)
OLD_SCRIPT_NOTE = ("{script} is the old name of ser2netweb.py (up to 2.9.x) and keeps working; "
                   "new set-ups use ser2netweb.py")


def run_helper(argv: list[str]) -> int:
    """`ser2netweb helper [...]`: the privileged helper (ser2netweb/helper/), as root from
    ser2netweb-helper.service. Before anything else of the command line, and never with
    SER2NETWEB_LIB_OVERRIDE (nothing but this program's own code runs as root)."""
    if not sys.platform.startswith("linux"):
        print("ser2netweb helper: a Linux service (CAN interfaces)", file=sys.stderr)
        return 2
    from ser2netweb.helper.daemon import main as helper_main

    return helper_main(argv)


def main(argv: list[str] | None = None, started_as: str = "") -> int:
    """The command line. ``started_as``: the name of the start script the user ran when it
    is not ser2netweb.py (the old ser2net.py), for one line in the start-up log."""
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--can-database-worker"]:  # a frozen build's CAN database parser process
        from .can.decode import dbc
        return dbc.worker_main()
    if argv[:1] == ["--console-regex-worker"]:  # a frozen build's console regex process
        from .sequences import regexwork
        return regexwork.worker_main()
    if argv[:1] == ["--change-history-worker"]:  # a frozen build's change history process
        from . import changes
        return changes.worker_main()
    if argv[:1] == ["--content-regex-worker"]:  # a frozen build's content rules process
        from . import contentworker
        return contentworker.worker_main()
    if argv[:1] == ["helper"]:
        return run_helper(argv[1:])
    if argv[:1] == ["history"]:  # stdlib only: no bootstrap needed
        from ser2netweb.history import cli as history_cli

        return history_cli.main(argv[1:])
    if argv[:1] == ["backup"]:  # (cryptography: says so when it is missing)
        apply_lib_override()
        from ser2netweb.history.archive import crypto as backup_crypto

        return backup_crypto.main(argv[1:])
    args = parse_args(argv)
    apply_lib_override()
    if args.licenses:
        return print_licenses()
    if args.uninstall_service:
        return _service_call(lambda ws: ws.uninstall(args.service_name, log=_say_line))
    if args.apply_update:  # stdlib only; it reads <data>/updates/request.json
        from ser2netweb.updates import install

        system_ca_certificates()
        return install.apply_update(args.data_dir, args.service_name)
    if args.make_update_mirror or args.check_update:  # stdlib only: no bootstrap needed
        system_ca_certificates()
        if args.make_update_mirror:
            return make_update_mirror(args.make_update_mirror, args.version)
        return check_update(args.config or os.path.join(args.data_dir, "config.json"))
    if args.update:
        # (where the installation installs nothing by itself, the standard library is
        # all it needs; a standalone binary and a pip install have their dependencies)
        system_ca_certificates()
        data_dir = args.data_dir
        if not args.data_dir_given and not args.config and _root_installer() is not None:
            # root, for the system's binary: its service's data, not a folder beside it
            data_dir = layout.PACKAGE_DATA_DIR
        return update(args.config or os.path.join(data_dir, "config.json"),
                      version=args.version if isinstance(args.version, str) else None,
                      source_dir=args.update_from, yes=args.yes,
                      service_name=args.service_name)
    if args.healthcheck:  # stdlib only: no bootstrap needed
        from ser2netweb import healthcheck

        ok, msg = healthcheck.check(args.config or os.path.join(args.data_dir, "config.json"))
        print(msg)
        return 0 if ok else 1

    config_path = args.config or os.path.join(args.data_dir, "config.json")
    split = split_layout_note(args)
    if split:
        print(f"ser2netweb: {split}", file=sys.stderr)
        from ser2netweb import standalone  # (its notes are the lines all.log gets at start-up)

        standalone.notes.append(split)
    if started_as:
        from ser2netweb import standalone

        standalone.notes.append(OLD_SCRIPT_NOTE.format(script=started_as))
    if args.service:
        return _service(args, config_path)

    # 1. dependencies. The one-off commands may run beside a running ser2netweb, so they
    # leave an out-of-date ./lib as it is (with a warning); a server start refreshes it.
    one_off = (args.about or args.set_password is not None or args.sign_out_all
               or args.reload or args.install_service)
    load_dependencies(args, refresh=not one_off)

    if args.about:
        return print_about()

    if args.set_password is not None or args.sign_out_all or args.reload:
        from ser2netweb import accounts

        return accounts.main(args, config_path)

    # 3. hand off
    runtime = _import_runtime()

    if args.install_service:
        if _service_call(lambda ws: ws.require_windows()):
            return 1
        if layout.kind() in layout.PIP_KINDS:
            # the service would run a Python and a package any later pip command can
            # change (a pipx venv is the user's own), as LocalSystem
            print("ser2netweb: --install-service needs the standalone exe "
                  "(ser2netweb-windows-x64.exe) or a source checkout; a pip / pipx install "
                  "can't be a Windows service (docs/WINDOWS.md)", file=sys.stderr)
            return 1
        def prepare(service_config: str):
            # runs once an existing service is stopped (the data directory then has no
            # running instance). First run: asks for the UI address; warnings (e.g. a
            # setting that was not saved) would otherwise only reach the service's log
            _store, loaded = runtime.prepare_config(service_config, args.reconfigure)
            for note in loaded.load_notes:
                _write_utf8(note + "\n")
            runtime.require_admin_tls(loaded.admin_ui)  # the service could not start without it
            return loaded

        # an upgrade keeps the data directory the service has unless --data-dir is given
        done: dict = {}
        rc = _service_call(lambda ws: done.update(config=ws.install(
            args.service_name, args.data_dir if args.data_dir_given else None, args.config,
            prepare=prepare, default_data_dir=os.path.abspath(args.data_dir),
            log=_say_line, allow_unsafe_location=args.allow_unsafe_location)))
        if rc == 0 and done.get("config") is not None:
            _print_firewall_hint(done["config"], args.service_name)
        return rc
    if os.name == "posix":
        # what the server creates (all.log, audit.log, traces, a mapping's log, tls/) is
        # for this account only, also in a data directory it doesn't make private
        os.umask(0o077)
    return runtime.main(config_path=config_path, reconfigure=args.reconfigure)


def split_layout_note(args: argparse.Namespace) -> str:
    """A warning when both --data-dir and --config are given and the config file is not in
    that directory: ser2netweb keeps its state next to the config file, not in --data-dir."""
    if not (args.config and args.data_dir_given):
        return ""
    folder = os.path.dirname(os.path.abspath(args.config))
    if os.path.normcase(os.path.abspath(args.data_dir)) == os.path.normcase(folder):
        return ""
    return (f"WARNING: --config {args.config} is not in --data-dir {args.data_dir}: ser2netweb "
            f"keeps the backups, logs and traces next to the config file, in {folder}")


def load_dependencies(args: argparse.Namespace, refresh: bool) -> None:
    """Make the bundled dependencies importable: the offline bootstrap into ./lib (a
    frozen build has everything inside). With ``refresh``, a ./lib installed for other
    pins (an upgrade) is brought up to date too. Its warnings go to the start-up log. A pip
    install's dependencies are pip's (and there is no bootstrap.py)."""
    if FROZEN or layout.kind() in layout.PIP_KINDS:
        return
    sys.path.insert(0, ROOT)  # ensure local packages (ser2netweb/, bootstrap) import first
    if not args.no_bootstrap:
        import bootstrap

        bootstrap.ensure(online=args.online, refresh_lib=refresh)
    else:
        lib = os.path.join(ROOT, "lib")
        if os.path.isdir(lib):
            sys.path.insert(0, lib)
        try:
            import bootstrap
        except ImportError:  # a package of ser2netweb without it: nothing to check
            return
        bootstrap.warn_if_stale()
    if bootstrap.notes:
        from ser2netweb import standalone  # (its notes are the lines all.log gets at start-up)

        standalone.notes.extend(bootstrap.notes)


def _import_runtime():
    """ser2netweb.runtime, which imports the dependencies. When they come from a ./lib an older
    release installed that could not be refreshed (the bootstrap said why) and lack what
    this version needs, the start stops with that instead of a traceback."""
    try:
        from ser2netweb import runtime
    except ImportError as e:
        bootstrap = sys.modules.get("bootstrap")
        if bootstrap is None or not bootstrap.lib_is_stale():
            raise
        raise SystemExit(f"ser2netweb: {e} — ./lib holds the dependencies of an older release, "
                         "and they could not be updated (see the warning before): run "
                         f"python3 bootstrap.py in {ROOT} as the account ser2netweb runs "
                         "as") from None
    return runtime


def _service(args: argparse.Namespace, config_path: str) -> int:
    """--service, as the Windows Service Control Manager starts it. The SCM waits about
    30 s for the process to connect (winservice.run), and refreshing ./lib after an
    upgrade can take longer, so the dependencies and the server load in the service's
    thread, once it is connected."""
    import threading

    from ser2netweb import winservice

    stop_asked = threading.Event()
    data_dir = os.path.dirname(os.path.abspath(config_path))
    ready_hooks: list = []  # winservice.run's on_ready: runtime.when_ready, once imported

    def serve() -> int:
        try:
            load_dependencies(args, refresh=True)
            runtime = _import_runtime()
        except SystemExit as e:  # a service has no console: all.log and the event log
            if isinstance(e.code, str):
                from ser2netweb import clock

                log = os.path.join(data_dir, "all.log")
                with contextlib.suppress(OSError), open(log, "a", encoding="utf-8") as fh:
                    fh.write(f"{clock.stamp()} {e.code}\n")
                winservice.report_event(args.service_name, (
                    f"The ser2netweb service '{args.service_name}' stopped: {e.code}\n\n"
                    f"Details: {log}"))
            raise
        for hook in ready_hooks:  # RUNNING once the server is ready
            runtime.when_ready(hook)
        if stop_asked.is_set():  # the SCM asked to stop while they loaded
            runtime.request_shutdown()
        return runtime.service_main(config_path, args.service_name)

    def stop() -> None:
        stop_asked.set()
        runtime = sys.modules.get("ser2netweb.runtime")
        if runtime is not None and hasattr(runtime, "request_shutdown"):
            runtime.request_shutdown()

    code: list[int] = []   # (run by hand: the reason in one line, not a traceback)
    failed = _service_call(lambda ws: code.append(ws.run(
        args.service_name, serve, stop, log_path=os.path.join(data_dir, ws.SERVICE_LOG),
        on_ready=ready_hooks.append)))
    return failed or code[0]


def _is_loopback(bind_ip: str) -> bool:
    import ipaddress

    try:
        return ipaddress.ip_address(bind_ip).is_loopback
    except ValueError:
        return bind_ip == "localhost"


def _listening_on(config) -> list[str]:
    """The addresses this configuration listens on: the admin UI, the mappings, the port
    pools, the CAN buses' network services, the cluster's UDP discovery."""
    out = [config.admin_ui.bind_ip]
    out += [m.network.bind_ip for m in config.mappings
            if m.enabled and getattr(m.network, "listens", False)]
    out += [p.bind_ip for p in config.pools if p.enabled]
    out += [ip for bus in config.can_buses if bus.enabled
            for _proto, ip, _port, _name in bus.listeners()]
    if config.cluster.enabled and config.cluster.key and config.cluster.discovery:
        out.append("0.0.0.0")
    return out


def _print_firewall_hint(config, service_name: str) -> None:
    """A LocalSystem service never sees the Windows Firewall prompt, so other hosts can't
    reach the admin UI, the mapping, pool and CAN service ports or the cluster until a rule
    is added. Print the exact command when anything listens beyond loopback (the firewall
    is not opened for the user: secure by default)."""
    if all(_is_loopback(ip) for ip in _listening_on(config)):
        return
    from ser2netweb import winservice

    _write_utf8(
        "\nWindows Firewall: this service listens for other hosts, which the firewall "
        "blocks until you allow it (a service gets no prompt). From an elevated prompt:\n  "
        + winservice.firewall_command(service_name) + "\n  (remove it later with: "
        f'netsh advfirewall firewall delete rule name="{winservice.display_name(service_name)}")'
        "\nSee docs/WINDOWS.md.\n")


def _service_call(fn) -> int:
    from ser2netweb import winservice

    try:
        fn(winservice)
    except winservice.ServiceError as e:
        print(f"ser2netweb: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
