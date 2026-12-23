"""Upgrading a v3.7.2 install to 3.8.0's mapping board settings (#251), and going back.

tests/fixtures/config-3.7.2.json was written by the real v3.7.2 code
(tests/make_config_fixture.py): the 3.5.0 fixture as 3.7.2 upgraded it, with what 3.6.0 to
3.7.2 added — the bootloader environment (a U-Boot profile whose 3.7 board settings are a
two-step webhook reset with its URLs and a header line, a keyed autoboot stop, a prompt,
pacing and a Linux login; a custom profile with another bootloader's templates; "PLC-1
raw" and "Serial bridge" with a default environment on them; the reset queue), the traffic
history's default size and Syslog forwarding. The test adds the data folder: snapshots of
"Telnet console" (pulled with the built-in settings, no default environment). It checks:

  * the current code reads the file as it is (nothing noted, nothing changed but the
    version that wrote it): AppConfig.from_dict moves nothing by itself;
  * the first start's load (ConfigStore.load: config.migrate_boards) gives each mapping
    its board in bootenv.boards: PLC-1 raw and Serial bridge their profile's settings
    (U-Boot; custom, with its templates), Telnet console U-Boot with the built-in settings
    (its snapshots), the others none; the default environments (bootenv.mappings) and the
    profiles stay exactly as 3.7.2 wrote them; a load note each; idempotent; no secret in
    a view (REST: boards and profiles REDACTED);
  * start-up (runtime.prepare_config): a save that fails is said, nothing audited; the
    next start saves and audits; an account change from the command line saves, prints
    the notes and audits it;
  * the real server on it: start-up saves the moved settings once (the 3.7.2 file kept in
    backups/), audits bootenv_board_migrated with the counts, logs the notes; restoring
    that 3.7.2 backup moves them again, audited; a restart changes nothing and audits
    nothing more;
  * a downgrade: the file 3.8.0 wrote, loaded by the v3.7.2 code itself (its package
    from `git archive v3.7.2`, in a child process) — nothing noted, no board anywhere in
    its section; its default-environment calls (an operator's list and one mapping's)
    show no board and none of the secrets; its PUT and DELETE of a default environment
    work; PLC-1 raw resets as before (its profile's webhook); its save drops the boards,
    and the next 3.8.0 start makes them again from the profiles. The tag: fetched
    (`git fetch --depth=1 origin tag v3.7.2`) when the clone lacks it — CI's shallow
    checkout; when that fails, CI (CI set) fails, elsewhere it is said and skipped.

Run: python3 tests/config/test_upgrade_from_3_7.py
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser, Server, free_port
from tests.config.test_upgrade_from_2_7 import walk
from tests.config.test_upgrade_from_3_2 import (TOKEN, call, dump, expected_changes,
                                                expected_notes, later_key)

from ser2netweb import __version__
from ser2netweb.bootenv import board as boardmod
from ser2netweb.bootenv.profile import REDACTED
from ser2netweb.config import AppConfig, ConfigStore

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
FIXTURE = os.path.join(HERE, "fixtures", "config-3.7.2.json")
PLC, TELNET, BRIDGE = "aaaa00000001", "aaaa00000002", "aaaa00000007"
SECRETS = ("dummy-stop-3.7.2", "dummy-login-3.7.2", "dummy-pdu-token-3.7.2",
           "pdu.example.invalid")
SNAPSHOT = {"id": "0123456789ab", "mapping": TELNET, "mapping_name": "Telnet console",
            "kind": "pull", "taken": 1765400000.0, "by": "op1", "job": "", "identity": {},
            "vars": {"bootdelay": "2"}, "size": None, "multiline": [], "unsafe": [],
            "notes": []}


def tail(text: str, what: str = "Traceback", n: int = 600) -> str:
    """Where `what` first is in `text` (else its end), at most n characters: an assertion's
    message stays short, its key fact first (run_all keeps only a failing file's tail)."""
    at = text.find(what)
    return (text[at:] if at >= 0 else text[-n:])[:n]


def kinds(boards: dict) -> dict:
    return {mid: b.get("type") for mid, b in boards.items()}


def original() -> dict:
    with open(FIXTURE, encoding="utf-8") as fh:
        return json.load(fh)


def data_folder(data: str) -> None:
    """What 3.7.2 left in its data folder: Telnet console's snapshot (a pull)."""
    folder = os.path.join(data, "bootenv", TELNET)
    os.makedirs(folder)
    with open(os.path.join(folder, "1765400000000-0123456789ab.json"), "w",
              encoding="utf-8") as fh:
        json.dump(SNAPSHOT, fh)


def test_roundtrip(orig: dict) -> None:
    cfg = AppConfig.from_dict(copy.deepcopy(orig))
    cfg.validate()
    assert cfg.load_notes == expected_notes(orig), f"loading 3.7.2's file noted: {cfg.load_notes}"
    saved = json.loads(json.dumps(cfg.to_dict()))
    diffs = {p: n for p, _o, n in walk(orig, saved)}
    assert diffs == expected_changes(orig), f"unexpected changes: {diffs}"
    assert cfg.bootenv_migrated == {} and cfg.bootenv["boards"] == {}
    print("load + validate + save: every 3.7.2 value kept, nothing noted, nothing moved "
          "by from_dict  OK")


def migrated(orig: dict) -> tuple[AppConfig, str]:
    """The start's load of the fixture with its data folder; (config, the folder)."""
    root = tempfile.mkdtemp(prefix="s2n_up37_")
    path = os.path.join(root, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(orig, fh)
    data_folder(root)
    return ConfigStore(path).load(), root


def test_migration(orig: dict) -> dict:
    cfg, root = migrated(orig)
    try:
        assert cfg.bootenv_migrated == {"from_profile": 2, "used": 1, "none": 4}, \
            cfg.bootenv_migrated
        notes = [n for n in cfg.load_notes if n.startswith("bootloader:")]
        assert notes == [
            "bootloader: mapping 'PLC-1 raw': board settings taken from profile 'lab-uboot'",
            "bootloader: mapping 'Telnet console': its bootloader was used before: U-Boot "
            "with the built-in settings",
            "bootloader: mapping 'Serial bridge': board settings taken from profile "
            "'dev-cli'"], notes
        boards = cfg.bootenv["boards"]
        lab = orig["bootenv"]["profiles"]["lab-uboot"]
        plc = boards[PLC]
        assert plc == boardmod.from_profile(lab) and plc["type"] == "uboot"
        assert plc["options"]["reset"]["webhook_mode"] == "two_step" and \
            plc["options"]["prompt"] == "=> " and plc["options"]["autoboot"]["key"] == "text"
        assert plc["options"]["line_delay_ms"] == 20 and plc["options"]["linux"]["sudo"] is True
        assert plc["credentials"] == lab["credentials"]
        bridge = boards[BRIDGE]
        assert bridge["type"] == "custom" and bridge["custom"]["set"] == \
            "config set {name} {value}" and bridge["options"]["prompt"] == "dev> "
        assert boards[TELNET] == boardmod.default_board("uboot")
        assert set(boards) == {PLC, TELNET, BRIDGE}
        # (the defaults and the profiles exactly as 3.7.2 wrote them)
        assert cfg.bootenv["mappings"] == orig["bootenv"]["mappings"]
        assert cfg.bootenv["profiles"] == orig["bootenv"]["profiles"]
        # idempotent: a second load of the same file moves the same, the saved one nothing
        again = ConfigStore(os.path.join(root, "config.json")).load()
        assert again.bootenv == cfg.bootenv
        out = json.loads(json.dumps(cfg.to_dict()))
        with open(os.path.join(root, "config.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh)
        third = ConfigStore(os.path.join(root, "config.json")).load()
        assert third.bootenv_migrated == {} and third.bootenv == cfg.bootenv
        # (only the bootenv section changed, and only by the boards)
        diffs = {p for p, _o, _n in walk(orig, out)}
        assert all(p[:2] == ("bootenv", "boards") or p in (("written_by",), ("bootenv",
                                                                             "boards"))
                   for p in diffs), diffs
        print("migration at the first start: PLC-1 raw and Serial bridge get their profile's "
              "settings (U-Boot, custom), Telnet console U-Boot's built-in (its snapshots), "
              "the others none; notes; the profiles kept; idempotent  OK")
        return out
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ------------------------------------------------------------------ start-up
def test_prepare_config(orig: dict) -> None:
    from ser2netweb import runtime
    root = tempfile.mkdtemp(prefix="s2n_up37p_")
    try:
        path = os.path.join(root, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(dump(orig))
        data_folder(root)
        env = {k: v for k, v in os.environ.items() if not k.startswith("SER2NETWEB_")}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(ConfigStore, "save",
                                   side_effect=OSError(28, "No space left on device")):
                _store, cfg = runtime.prepare_config(path)
            assert any("could not update config.json at start-up" in n and
                       "the mappings' bootloader settings moved from the profiles are saved "
                       "with the next change" in n for n in cfg.load_notes), cfg.load_notes
            assert cfg.bootenv_migrated["from_profile"] == 2   # (for the save that persists it)
            assert audit_lines(root) == []
            with open(path, encoding="utf-8") as fh:
                assert json.load(fh) == orig   # (nothing written)
            _store, cfg = runtime.prepare_config(path)
            assert cfg.bootenv_migrated == {}   # (saved and audited)
            assert len(audit_lines(root)) == 1
            with open(path, encoding="utf-8") as fh:
                saved = json.load(fh)
            assert set(saved["bootenv"]["boards"]) == {PLC, TELNET, BRIDGE}
        print("start-up: a save that fails is said (saved with the next change), nothing "
              "audited; the next start saves and audits once  OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_cli_account(orig: dict) -> None:
    """An account change from the command line while no server runs: it loads (moves),
    saves, prints the notes and audits the move as its own change does."""
    import contextlib
    import io

    from ser2netweb import accounts
    root = tempfile.mkdtemp(prefix="s2n_up37c_")
    try:
        path = os.path.join(root, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(dump(orig))
        data_folder(root)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            accounts.apply_here({"action": "sign_out_all"}, path)
        assert "ser2netweb: bootloader: mapping 'PLC-1 raw': board settings taken from " \
            "profile 'lab-uboot'" in err.getvalue(), err.getvalue()
        lines = audit_lines(root)
        assert len(lines) == 1 and lines[0].rstrip("\n").split("\t")[4] == accounts.ACTOR, lines
        with open(path, encoding="utf-8") as fh:
            saved = json.load(fh)
        assert set(saved["bootenv"]["boards"]) == {PLC, TELNET, BRIDGE}
        assert ConfigStore(path).load().bootenv_migrated == {}   # (nothing left to move)
        print("command line: an account change saves the move, prints its notes, audits it  "
              "OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ------------------------------------------------------------------ the server
def boot_config(orig: dict, port: int) -> dict:
    """The fixture with free ports for what listens and nothing that reaches past this
    machine (as test_upgrade_from_3_2's, and Syslog on 127.0.0.1)."""
    from tests.config.test_upgrade_from_3_2 import boot_config as boot32
    boot = boot32(orig, port)
    boot["syslog"].update(host="127.0.0.1", port=free_port())
    return boot


def audit_lines(data: str) -> list[str]:
    try:
        with open(os.path.join(data, "audit.log"), encoding="utf-8") as fh:
            return [ln for ln in fh if "\tbootenv_board_migrated\t" in ln]
    except FileNotFoundError:
        return []


def test_server(orig: dict) -> None:
    root = tempfile.mkdtemp(prefix="s2n_up37s_")
    try:
        srv = Server(data_dir=os.path.join(root, "data"))
        boot = boot_config(orig, srv.port)
        with open(srv.config_path, "w", encoding="utf-8") as fh:
            fh.write(dump(boot))
        data_folder(srv.data)
        with srv:
            log = srv.output()
            assert "Traceback" not in log, f"a traceback in the server's log: {tail(log)}"
            assert "bootloader: mapping 'PLC-1 raw': board settings taken from profile " \
                "'lab-uboot'" in log, f"no load note for PLC-1 raw; the log ends: {log[-500:]}"
            saved = srv.saved_config()
            assert saved["written_by"] == __version__
            boards = saved["bootenv"]["boards"]
            assert kinds(boards) == {PLC: "uboot", TELNET: "uboot", BRIDGE: "custom"}, \
                f"the boards saved at start: {kinds(boards)}"
            assert saved["bootenv"]["mappings"] == boot["bootenv"]["mappings"]
            diffs = {p for p, _o, _n in walk(boot, saved)}
            assert all(p[:2] == ("bootenv", "boards") or p in (("written_by",),
                                                                ("bootenv", "boards"))
                       for p in diffs), diffs
            store = ConfigStore(srv.config_path)
            assert dump(boot) in [store.read_backup(n) for n in store.backup_names()], \
                "the untouched 3.7.2 config.json is not in backups/"
            lines = audit_lines(srv.data)
            assert len(lines) == 1 and lines[0].split("\t")[3] == (
                "bootloader settings moved from the profiles to the mappings: 2 from their "
                "default environment's profile, 1 used before (U-Boot, built-in settings), "
                "4 without a bootloader"), lines
            # no secret in a view: the boards and the profiles REDACTED (an operator's token)
            st, doc = call(srv.base, "GET", f"/api/v1/mappings/{PLC}/bootloader", TOKEN)
            assert st == 200 and doc["board"]["credentials"]["stop_string"] == REDACTED, \
                f"GET bootloader: {st} {str(doc)[:300]}"
            st, profiles = call(srv.base, "GET", "/api/v1/bootenv/profiles", TOKEN)
            st2, rows = call(srv.base, "GET", "/api/v1/bootenv/rows", TOKEN)
            assert st == st2 == 200 and rows[TELNET] == {"type": "uboot",
                                                        "status": "no_default",
                                                        "dirty": False}, rows
            assert rows[PLC]["status"] == "unread" and rows["aaaa00000003"]["type"] == "none"
            for text in (json.dumps(doc), json.dumps(profiles)):
                assert not any(s in text for s in SECRETS), \
                    f"a secret in a view: {[s for s in SECRETS if s in text]}"
            assert all(p["legacy_board"] for p in profiles["profiles"]), \
                f"legacy_board: {[(p['name'], p['legacy_board']) for p in profiles['profiles']]}"
            # an admin's change through the pages: the board set to none (kept as such: a
            # later start's migration — this build may still say 3.7 — leaves it alone)
            admin = Browser(srv.base)
            admin.login("admin", "old-admin-pass-1")
            req = urllib.request.Request(
                srv.base + f"/api/mappings/{TELNET}/bootloader", method="PUT",
                data=json.dumps({"type": "none"}).encode(),
                headers={"X-CSRF-Token": admin.csrf(), "Content-Type": "application/json"})
            st, _h, body = admin._open(req)
            assert st == 200 and json.loads(body)["board"]["type"] == "none", \
                f"PUT bootloader: {st} {body[:300]!r}"
            assert srv.saved_config()["bootenv"]["boards"][TELNET] == {"type": "none"}
            assert TELNET not in srv.saved_config()["bootenv"]["mappings"]
            print("boot: the moved settings saved once (the 3.7.2 file in backups/), audited "
                  "with the counts, noted in the log; no secret in a view; rows; an admin's "
                  "change  OK")
            # restoring the 3.7.2 file (a backup): moved again — the restore's save audits it
            name = next(n for n in store.backup_names() if store.read_backup(n) == dump(boot))
            st, _h, page = admin.post("/settings/backups/restore", {"name": name})
            assert st == 200, page[:400]   # (the page in Turkish: the fixture's language)
            restored = srv.saved_config()
            assert kinds(restored["bootenv"].get("boards", {})) == {
                PLC: "uboot", TELNET: "uboot", BRIDGE: "custom"}, \
                f"the boards after the restore: {kinds(restored['bootenv'].get('boards', {}))}"
            assert len(audit_lines(srv.data)) == 2, audit_lines(srv.data)
            out_now = srv.output()
            assert "configuration restored from backup" in out_now and out_now.count(
                "board settings taken from profile 'lab-uboot'") >= 2, \
                f"the restore's notes are not in the log; it ends: {out_now[-500:]}"
            print("restore of the 3.7.2 backup: the boards made again from its profiles, "
                  "noted, audited by the restore's save  OK")
            saved = srv.saved_config()
            srv.stop()
            srv.start()
            assert srv.saved_config() == saved, "a restart changed config.json"
            assert len(audit_lines(srv.data)) == 2, audit_lines(srv.data)
            since = srv.output().split("ser2netweb starting")[-1]
            assert "board settings taken from" not in since, \
                f"the restart moved boards again: {tail(since, 'board settings taken from')}"
            assert "Traceback" not in srv.output(), \
                f"a traceback in the server's log: {tail(srv.output())}"
            print("after a restart: nothing moved again, nothing audited  OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ------------------------------------------------------------------ back to 3.7.2
TAG = "v3.7.2"
CHILD = r"""
import asyncio, contextlib, json, os, sys
root, path, out = sys.argv[1:4]
sys.path.insert(0, root)
import ser2netweb
def same(p):   # (Windows: case, short 8.3 names, separators)
    return os.path.normcase(os.path.realpath(p))
here = same(os.path.dirname(ser2netweb.__file__))
assert here == same(os.path.join(root, "ser2netweb")), f"not 3.7.2's copy: {here}"
assert ser2netweb.__version__ == "3.7.2", f"version {ser2netweb.__version__}"
from ser2netweb.config import AppConfig, ConfigStore
from ser2netweb.bootenv.service import BootEnv, Source
from ser2netweb.sequences.jobs import Who
from ser2netweb.web.routes.bootenv import BootenvCalls
with open(path, encoding="utf-8") as fh:
    doc = json.load(fh)
cfg = AppConfig.from_dict(doc)
seen = {"notes": [n for n in cfg.load_notes if "newer version" not in n],
        "unknown": cfg.unknown_keys, "keys": sorted(cfg.bootenv),
        "entries": {mid: sorted(e) for mid, e in cfg.bootenv["mappings"].items()}}
class State: pass
state = State()
state.config, state.data_dir = cfg, None
state.bootenv = BootEnv(state)
@contextlib.asynccontextmanager
async def edit_config():
    yield
state.edit_config = edit_config
state.audit = lambda *a, **k: None
calls = BootenvCalls(state)
class Req:
    def __init__(self, mid, body=None):
        self.path_params = {"mid": mid}
        self._body = body
        self.headers = {"content-type": "application/json"}
        self.query_params = {}
    async def body(self):
        return json.dumps(self._body).encode() if self._body is not None else b""
    async def json(self):
        return self._body
op = Who("op1", "operator", "op1", "127.0.0.1", True)
token = Who("provision", "bootenv-apply", "provision", "127.0.0.1", True)
admin = Who("admin", "admin", "admin", "127.0.0.1", True)
views = []
for who in (op, token):
    views.append(asyncio.run(calls.defaults_list(None, who)).body.decode())
    for mid in ("aaaa00000001", "aaaa00000002", "aaaa00000007"):
        views.append(asyncio.run(calls.default_get(Req(mid), who)).body.decode())
seen["views"] = views
plc = state.bootenv.connection_profile("aaaa00000001")
seen["plc_reset"] = plc["options"]["reset"]["method"] + "/" + \
    plc["options"]["reset"]["webhook_mode"]
seen["plc_prompt"] = plc["options"]["prompt"]
telnet = state.bootenv.connection_profile("aaaa00000002")
seen["telnet_reset"] = telnet["options"]["reset"]["method"]
r = asyncio.run(calls.default_put(Req("aaaa00000001", {
    "profile": "lab-uboot", "values": {"ip": "10.0.0.32", "outlet": "3"}}), admin))
seen["put"] = [r.status_code, cfg.bootenv["mappings"]["aaaa00000001"]["values"]]
r = asyncio.run(calls.default_delete(Req("aaaa00000007"), admin))
seen["delete"] = [r.status_code, "aaaa00000007" in cfg.bootenv["mappings"]]
ConfigStore(out).save(cfg)   # (what 3.7.2 writes back)
print(json.dumps(seen))
"""


FETCH_S = 60   # (well below run_all's limit per file)


def _git(*args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    """git in the clone, never asking for a password (GIT_TERMINAL_PROMPT=0)."""
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          timeout=timeout, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def downgrade_code() -> str:
    """git's tree of the v3.7.2 package; the tag fetched when the clone lacks it (CI's
    shallow checkout: --depth=1 only for a shallow clone, which a full one must not
    become). "" when it can't be had outside CI; under CI that fails, saying why."""
    why = ""
    try:
        if _git("cat-file", "-e", f"{TAG}:ser2netweb").returncode == 0:
            return TAG
        shallow = _git("rev-parse", "--is-shallow-repository").stdout.strip() == "true"
        got = _git("fetch", *(["--depth=1"] if shallow else []), "origin", "tag", TAG,
                   timeout=FETCH_S)
        if got.returncode == 0 and _git("cat-file", "-e", f"{TAG}:ser2netweb").returncode == 0:
            return TAG
        why = got.stderr.strip()[-500:] or f"git fetch answered {got.returncode}"
    except FileNotFoundError:
        why = "git is not installed"
    except subprocess.TimeoutExpired:
        why = f"git fetch took more than {FETCH_S} s"
    if os.environ.get("CI"):
        raise AssertionError(f"CI: the tag {TAG} could not be had for the downgrade check "
                             f"(it needs v3.7.2's code): {why}")
    return ""


def unpack(archive: bytes, folder: str) -> None:
    """`git archive`'s tar into `folder` (Python's tarfile: Windows' own tar reads a tape
    by default), never outside it — the "data" filter where tarfile has it, else every
    member checked: no absolute path, no "..", no link."""
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(folder, filter="data")
            return
        for member in tar.getmembers():
            parts = member.name.replace("\\", "/").split("/")
            if member.name.startswith(("/", "\\")) or ".." in parts or ":" in parts[0] \
                    or not (member.isfile() or member.isdir()):
                raise AssertionError(f"git archive gave an unsafe member: {member.name!r}")
        tar.extractall(folder)   # (every member checked just above)


def child_env() -> dict:
    """The 3.7.2 child's environment: measured by no coverage run (tests/coverage_run.py:
    its copy of the package is deleted before the report) — COVERAGE_PROCESS_START empty
    (the .pth hook only sets it when unset), no SER2NETWEB_COV_DATA, no hook folder (its
    sitecustomize) on PYTHONPATH."""
    env = dict(os.environ, COVERAGE_PROCESS_START="")
    env.pop("SER2NETWEB_COV_DATA", None)
    paths = [p for p in env.get("PYTHONPATH", "").split(os.pathsep)
             if p and not os.path.isfile(os.path.join(p, "sitecustomize.py"))]
    if paths:
        env["PYTHONPATH"] = os.pathsep.join(paths)
    else:
        env.pop("PYTHONPATH", None)
    return env


def test_downgrade(written: dict) -> None:
    tag = downgrade_code()
    if not tag:
        print(f"downgrade: skipped (no {TAG} tag here, and it could not be fetched)")
        return
    tmp = tempfile.mkdtemp(prefix="s2n_down37_")
    try:
        archive = subprocess.run(["git", "archive", tag, "ser2netweb"], cwd=ROOT,
                                 check=True, capture_output=True).stdout
        code = os.path.join(tmp, "code")
        os.makedirs(code)
        unpack(archive, code)
        path = os.path.join(tmp, "written.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(written, fh)
        data = os.path.join(tmp, "data")
        out = os.path.join(data, "config.json")
        res = subprocess.run([sys.executable, "-c", CHILD, code, path, out], cwd=tmp,
                             capture_output=True, text=True, encoding="utf-8", timeout=120,
                             env=child_env())
        lines = res.stderr.strip().splitlines() or ["(no stderr)"]
        assert res.returncode == 0, f"the 3.7.2 child failed: {lines[-1][:300]} — stderr: " \
                                    f"{tail(res.stderr, 'Traceback', 1200)}"
        seen = json.loads(res.stdout.strip().splitlines()[-1])
        # 3.7.2 sees no board at all: notes nothing of them (what it notes of the fixture
        # itself — on Windows its Linux update folder — is not this test's concern), none
        # in its section or its answers
        noted = [n for n in seen["notes"]
                 if any(w in n.lower() for w in ("bootloader", "bootenv", "boards"))]
        unknown = [k for k in seen["unknown"] if not later_key(k)]   # (3.12.0's own)
        assert not noted and not unknown, \
            f"3.7.2 noted the boards: {noted[:3]}; unknown keys: {unknown[:5]}"
        assert seen["keys"] == ["mappings", "profiles", "reset_queue"], \
            f"3.7.2's bootenv section has {seen['keys']}"
        assert seen["entries"] == {PLC: ["expect", "mode", "profile", "values"],
                                   BRIDGE: ["mode", "profile", "values"]}, \
            f"3.7.2's default environments: {seen['entries']}"
        assert written["bootenv"]["boards"][PLC]["credentials"]["stop_string"] == SECRETS[0]
        leaks = [v for v in seen["views"] if '"board"' in v or any(s in v for s in SECRETS)]
        assert not leaks, f"3.7.2 showed a board or a secret in {len(leaks)} answer(s): " \
                          f"{[s for s in SECRETS if s in leaks[0]]} {leaks[0][:200]}"
        # ... runs from the profiles' own settings, as before; edits its defaults as before
        assert (seen["plc_reset"], seen["plc_prompt"]) == ("webhook/two_step", "=> "), \
            f"PLC-1 raw under 3.7.2: reset {seen['plc_reset']}, prompt {seen['plc_prompt']!r}"
        assert seen["telnet_reset"] == "none", \
            f"Telnet console under 3.7.2: reset {seen['telnet_reset']}"
        assert seen["put"] == [200, {"ip": "10.0.0.32", "outlet": "3"}], \
            f"3.7.2's PUT default: {seen['put']}"
        assert seen["delete"] == [200, False], f"3.7.2's DELETE default: {seen['delete']}"
        # its save drops the boards; the next 3.8.0 start makes them again from the profiles
        with open(out, encoding="utf-8") as fh:
            back = json.load(fh)
        assert back["written_by"] == "3.7.2" and "boards" not in back["bootenv"], \
            f"3.7.2 saved: written_by {back['written_by']}, bootenv keys {sorted(back['bootenv'])}"
        data_folder(data)
        cfg = ConfigStore(out).load()
        assert cfg.bootenv_migrated == {"from_profile": 1, "used": 1, "none": 5}, \
            f"moved again after 3.7.2's save: {cfg.bootenv_migrated}"
        assert cfg.bootenv["boards"] == {PLC: written["bootenv"]["boards"][PLC],
                                         TELNET: boardmod.default_board("uboot")}, \
            f"the boards made again: {kinds(cfg.bootenv['boards'])}"
        print("downgrade: 3.7.2 reads the file 3.8.0 wrote without a note and sees no board "
              "(none in its default-environment answers, no secret); it runs PLC-1 raw from "
              "its profile's settings and edits defaults as before; after its save the next "
              "3.8.0 start makes the boards again from the profiles  OK")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> None:
    orig = original()
    test_roundtrip(orig)
    written = test_migration(orig)
    test_downgrade(written)
    test_prepare_config(orig)
    test_cli_account(orig)
    test_server(orig)
    print("\nPASS: upgrade from a v3.7.2 config and data folder (board settings), and back")


if __name__ == "__main__":
    main()
