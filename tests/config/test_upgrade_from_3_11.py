"""Upgrading a v3.11.0 install to 3.12.0's burst for a lone sender (tx.burst_ms, #291), and
going back.

tests/fixtures/config-3.11.0-can.json was written by the real v3.11.0 code (its package
from `git archive v3.11.0`, saved with its own ConfigStore): a CAN bus whose transmission
settings are all off their defaults, with a periodic frame. It checks:

  * the current code reads the file without a note and nothing refused; the bus is as
    3.11.0 wrote it, with tx.burst_ms at its default (8 ms: the burst is on); the next save
    adds that key and changes nothing else of the bus; the store loads it the same way;
  * a downgrade: the file 3.12.0 writes with tx.burst_ms 20, loaded by the v3.11.0 code
    itself (in a child process) — the key noted as not a setting of that version (the
    note says it is left out at the next save), every other setting of the bus as 3.12.0
    wrote it, nothing refused, its own edit check passes; its save drops the key, and
    3.12.0 then reads that file with the default again. The tag: fetched when the clone
    lacks it (CI's shallow checkout); when that fails, CI (CI set) fails, elsewhere it is
    said and skipped.

Run: python3 tests/config/test_upgrade_from_3_11.py
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests.config.test_upgrade_from_3_2 import later_key
from tests.config.test_upgrade_from_3_7 import FETCH_S, _git, child_env, tail, unpack

from ser2netweb.config import AppConfig, ConfigStore

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
FIXTURE = os.path.join(HERE, "fixtures", "config-3.11.0-can.json")
BUS = "c3110bench01"
TAG = "v3.11.0"


def original() -> dict:
    with open(FIXTURE, encoding="utf-8") as fh:
        return json.load(fh)


def test_upgrade(orig: dict) -> dict:
    assert orig["written_by"] == "3.11.0" and "burst_ms" not in orig["can_buses"][0]["tx"]
    cfg = AppConfig.from_dict(copy.deepcopy(orig))
    assert cfg.load_notes == [] and cfg.unknown_keys == [], (cfg.load_notes, cfg.unknown_keys)
    assert cfg.problems() == [], cfg.problems()
    bus = cfg.get_can_bus(BUS)
    assert bus is not None and bus.tx.burst_ms == 8, bus
    assert (bus.tx.window, bus.tx.stuck_ms, len(bus.tx.periodic)) == (6, 500, 1), bus.tx
    bus.validate_input()
    now = cfg.to_dict()["can_buses"][0]
    assert now["tx"].pop("burst_ms") == 8, now["tx"]
    assert now == orig["can_buses"][0], "the bus changed beyond the new key"
    d = tempfile.mkdtemp(prefix="s2n_up311_")
    try:
        path = os.path.join(d, "config.json")
        shutil.copyfile(FIXTURE, path)
        loaded = ConfigStore(path).load()
        assert loaded.get_can_bus(BUS).tx.burst_ms == 8 and loaded.load_notes == [], \
            loaded.load_notes
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("upgrade: the 3.11.0 file loads without a note; its bus as written, tx.burst_ms "
          "8 (on); a save adds only that key  OK")
    # what 3.12.0 writes with a burst of its own
    bus.tx.burst_ms = 20
    d = tempfile.mkdtemp(prefix="s2n_up311_")
    try:
        path = os.path.join(d, "config.json")
        ConfigStore(path).save(cfg)
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ back to 3.11.0
CHILD = r"""
import json, os, sys
root, path, out = sys.argv[1:4]
sys.path.insert(0, root)
import ser2netweb
def same(p):   # (Windows: case, short 8.3 names, separators)
    return os.path.normcase(os.path.realpath(p))
here = same(os.path.dirname(ser2netweb.__file__))
assert here == same(os.path.join(root, "ser2netweb")), f"not 3.11.0's copy: {here}"
assert ser2netweb.__version__ == "3.11.0", f"version {ser2netweb.__version__}"
from ser2netweb.config import AppConfig, ConfigStore
with open(path, encoding="utf-8") as fh:
    doc = json.load(fh)
cfg = AppConfig.from_dict(doc)
bus = cfg.can_buses[0]
bus.validate_input()
seen = {"notes": [n for n in cfg.load_notes if "newer version" not in n],
        "unknown": cfg.unknown_keys, "problems": cfg.problems(), "bus": bus.to_dict()}
ConfigStore(out).save(cfg)
print(json.dumps(seen))
"""


def downgrade_code() -> str:
    """git's tree of the v3.11.0 package; the tag fetched when the clone lacks it (CI's
    shallow checkout: --depth=1 only for a shallow clone). "" when it can't be had outside
    CI; under CI that fails, saying why."""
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
                             f"(it needs v3.11.0's code): {why}")
    return ""


def test_downgrade(written: dict) -> None:
    assert written["can_buses"][0]["tx"]["burst_ms"] == 20
    tag = downgrade_code()
    if not tag:
        print(f"SKIP the downgrade: no {TAG} tag here, and it could not be fetched")
        return
    tmp = tempfile.mkdtemp(prefix="s2n_down311_")
    try:
        archive = subprocess.run(["git", "archive", tag, "ser2netweb"], cwd=ROOT,
                                 check=True, capture_output=True).stdout
        code = os.path.join(tmp, "code")
        os.makedirs(code)
        unpack(archive, code)
        path = os.path.join(tmp, "written.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(written, fh)
        out = os.path.join(tmp, "data", "config.json")
        res = subprocess.run([sys.executable, "-c", CHILD, code, path, out], cwd=tmp,
                             capture_output=True, text=True, encoding="utf-8", timeout=120,
                             env=child_env())
        lines = res.stderr.strip().splitlines() or ["(no stderr)"]
        assert res.returncode == 0, f"the 3.11.0 child failed: {lines[-1][:300]} — stderr: " \
                                    f"{tail(res.stderr, 'Traceback', 1200)}"
        seen = json.loads(res.stdout.strip().splitlines()[-1])
        others = [k for k in seen["unknown"] if k != "can_buses[0].tx.burst_ms"]
        assert len(others) == len(seen["unknown"]) - 1 and all(map(later_key, others)), \
            seen["unknown"]   # (the others: 3.13.0's)
        assert seen["problems"] == [], seen["problems"]
        noted = [n for n in seen["notes"] if "CAN bus" in n]
        assert len(noted) == 1 and "not settings of this version" in noted[0] \
            and noted[0].endswith(": tx.burst_ms"), noted
        want = copy.deepcopy(written["can_buses"][0])
        del want["tx"]["burst_ms"]
        assert seen["bus"] == want, "3.11.0 read the bus otherwise than 3.12.0 wrote it"
        with open(out, encoding="utf-8") as fh:
            back = json.load(fh)
        assert back["written_by"] == "3.11.0" and back["can_buses"][0] == want, \
            f"3.11.0 saved: written_by {back['written_by']}, tx {back['can_buses'][0]['tx']}"
        cfg = ConfigStore(out).load()
        assert cfg.get_can_bus(BUS).tx.burst_ms == 8 and cfg.load_notes == [], cfg.load_notes
        print("downgrade: 3.11.0 reads the file 3.12.0 wrote, notes tx.burst_ms as not its "
              "setting and keeps every other one; its save drops the key, and 3.12.0 reads "
              "that with the default again  OK")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> None:
    orig = original()
    written = test_upgrade(orig)
    test_downgrade(written)
    print("\nPASS: upgrade from a v3.11.0 config (tx.burst_ms), and back")


if __name__ == "__main__":
    main()
