"""The account commands' edges (ser2netweb/accounts.py), in-process, next to
test_account_recovery.py's end-to-end runs:

  * a change made in memory can be undone (a save that failed): --sign-out-all's old
    session key comes back;
  * the request folder a running instance reads: leftovers (an answer nobody read, a
    temporary file) go once they are ten minutes old and not before, a request that is
    not JSON or carries no time is answered "unreadable" (never applied), one withdrawn
    while it was taken is skipped;
  * the command's wait: a request taken just as the command gave up waiting is still
    answered; one taken and never answered ends with an error that points at the log;
  * the password read from a terminal is asked twice (and checked);
  * as root: a data directory that does not exist, or an owner the command can't become,
    is refused with what to do;
  * without a running instance: a config.json that is not JSON, or a data directory that
    can't be written, is refused with the file's name - nothing half done;
  * an instance that runs without the lock (older, or one the lock can't reach) but
    answers /healthz takes the change, --reload included; one from before 2.9.0 is told
    apart from other refusals;
  * another account command still busy: --reload says to run it again in a moment;
  * the command line: a data directory the user can't enter, a terminal that went away
    (an OSError on stdin) - exit code 1 with a message, never a traceback.

Run: python3 tests/web/test_account_commands.py
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import accounts, datalock
from ser2netweb.config import AppConfig
from ser2netweb.web.auth import hash_password, verify_password

PW = "first-pass-1"
NEW = "second-pass-2"


@contextlib.contextmanager
def patched(obj, **values):
    """Set attributes of `obj` for the with block, then put the old values back."""
    old = {k: getattr(obj, k) for k in values}
    for k, v in values.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


@contextlib.contextmanager
def data_dir(users=None):
    """A data directory with a config.json holding `users` (None: no config.json)."""
    d = tempfile.mkdtemp(prefix="s2n_acct_")
    try:
        if users is not None:
            with open(os.path.join(d, "config.json"), "w", encoding="utf-8") as fh:
                json.dump({"users": users, "secret_key": "k" * 64}, fh)
        yield d
    finally:
        datalock.release(d)
        shutil.rmtree(d, ignore_errors=True)


def admin_users():
    return [{"username": "admin", "password_hash": hash_password(PW), "role": "admin",
             "pwd_version": 1}]


def refused(fn, *args, contains=""):
    try:
        fn(*args)
    except accounts.AccountError as e:
        assert contains in str(e), (contains, str(e))
        return str(e)
    raise AssertionError(f"not refused (wanted {contains!r})")


class Instance:
    """A running ser2netweb's side of the hand-over, in a thread: takes every request in
    <data>/admin-requests/ and answers it with answer(request) -> (ok, message)."""

    def __init__(self, d, answer):
        self.d, self.answer, self.taken = d, answer, []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.wait(0.05):
            if not self._waiting():
                continue
            # (taken 0.1 s after it is seen, as a running instance's slower polls do: one
            # taken in the instant it was posted was answered "expired" on a Windows runner,
            # whose precise wall clock (Python 3.13+) can step back a little, so that the
            # request seemed to come from the future)
            if self._stop.wait(0.1):
                return
            for rid, request in accounts.take_requests(self.d):
                self.taken.append(request)
                ok, message = self.answer(request) if request is not None else (False, "expired")
                accounts.answer(self.d, rid, ok, message)

    def _waiting(self):
        try:
            return any(n.endswith(".req")
                       for n in os.listdir(os.path.join(self.d, accounts.REQUEST_DIR)))
        except OSError:
            return False

    def close(self):
        self._stop.set()
        self._thread.join(5)


def test_undo():
    cfg = AppConfig()
    cfg.secret_key = "s" * 64
    change = accounts.apply(cfg, {"action": "sign_out_all"})
    assert cfg.secret_key != "s" * 64 and len(cfg.secret_key) == 64
    assert change.action == "sessions_revoke_all" and "signed out" in change.message
    change.undo()
    assert cfg.secret_key == "s" * 64, "a failed save puts the old session key back"
    refused(accounts.apply, cfg, {"action": "drop_tables"}, contains="unknown request 'drop_tables'")
    print("an in-memory change undone (old session key back); unknown actions refused  OK")


def test_request_folder_leftovers():
    with data_dir() as d:
        rd = os.path.join(d, accounts.REQUEST_DIR)
        os.makedirs(rd)
        old_res, new_res = os.path.join(rd, "0" * 16 + ".res"), os.path.join(rd, "1" * 16 + ".res")
        tmp_file, odd_name = os.path.join(rd, ".abc.tmp"), os.path.join(rd, "NOT-AN-ID.req")
        for p in (old_res, new_res, tmp_file, odd_name):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("{}")
        hour_ago = time.time() - 3600
        for p in (old_res, tmp_file, odd_name):
            os.utime(p, (hour_ago, hour_ago))
        assert accounts.take_requests(d) == [], "nothing there is a request"
        assert sorted(os.listdir(rd)) == [os.path.basename(new_res)], \
            "leftovers older than ten minutes go, a fresh answer stays for its command"

        # unreadable requests: not JSON, no time, a time that is no number
        ids = []
        for text in ("{not json", json.dumps({"action": "sign_out_all"}),
                     json.dumps({"action": "sign_out_all", "time": "soon"}), "[1, 2]"):
            rid = accounts.post_request(d, {"action": "x"})
            with open(os.path.join(rd, rid + ".req"), "w", encoding="utf-8") as fh:
                fh.write(text)
            ids.append(rid)
        got = accounts.take_requests(d)
        assert sorted(got) == sorted((rid, None) for rid in ids), got
        assert not [n for n in os.listdir(rd) if n.endswith((".req", ".work"))], os.listdir(rd)

        # withdrawn while it is taken: the rename fails, the request is skipped
        rid = accounts.post_request(d, {"action": "sign_out_all"})
        os.makedirs(os.path.join(rd, rid + ".work", "busy"))  # (a rename can't replace it)
        assert accounts.take_requests(d) == [], "a request that can't be taken is not applied"
        assert os.path.isfile(os.path.join(rd, rid + ".req")), "...and left to its command"
        # a request folder that is not one: nothing to take
        shutil.rmtree(rd)
        with open(rd, "w", encoding="utf-8") as fh:
            fh.write("")
        assert accounts.take_requests(d) == []
    print("request folder: old leftovers removed (fresh ones kept), unreadable requests "
          "answered not applied, one that can't be taken skipped  OK")


def test_wait_answer_after_taken():
    with data_dir() as d:
        rd = os.path.join(d, accounts.REQUEST_DIR)
        # taken just as the command stops waiting for that: its answer is still awaited
        rid = accounts.post_request(d, {"action": "sign_out_all"})
        calls = []

        def sleep(s):
            calls.append(s)
            if len(calls) == 1:   # the instance takes it now ...
                (got_id, req), = accounts.take_requests(d)
                assert got_id == rid and req["action"] == "sign_out_all"
            elif answering:       # ... and answers once the command waits for the answer
                accounts.answer(d, rid, True, "done late")
            time.sleep(s)

        answering = []
        orig_remove = os.remove

        def remove(path):
            try:
                return orig_remove(path)
            finally:  # (the command found its request taken: from now on it waits)
                if path.endswith(rid + ".req"):
                    answering.append(path)
        with patched(accounts.os, remove=remove):
            result = accounts.wait_answer(d, rid, take_s=0.3, answer_s=30, sleep=sleep)
        assert result == (True, "done late"), result
        assert answering, "the answer came after the command's wait for a taker ended"
        assert os.listdir(rd) == [], "the answer is removed once read"

        # taken, then nothing: an error that says where to look
        rid = accounts.post_request(d, {"action": "sign_out_all"})
        accounts.take_requests(d)
        t0 = time.monotonic()
        refused(accounts.wait_answer, d, rid, 0.0, 0.3, contains="did not answer; see its log")
        assert time.monotonic() - t0 < 5
        # a gone() that says the instance stopped: withdrawn at once
        rid = accounts.post_request(d, {"action": "sign_out_all"})
        assert accounts.wait_answer(d, rid, 30, gone=lambda: True) is None
        assert not os.path.exists(os.path.join(rd, rid + ".req")), "withdrawn"
    print("wait: a request taken as the wait ended is still answered; taken and never "
          "answered: an error naming the log; gone(): withdrawn  OK")


def test_password_from_a_terminal():
    asked = []

    class Tty(io.StringIO):
        def isatty(self):
            return True

    def getpass(prompt):
        asked.append(prompt)
        return answers.pop(0)

    answers = [NEW, NEW, NEW, "something-else-1"]
    with patched(accounts.getpass, getpass=getpass):
        assert accounts.read_password(Tty()) == NEW
        assert asked == ["New password (at least 8 characters): ", "The same again: "], asked
        refused(accounts.read_password, Tty(), contains="do not match")
        assert answers == [], "both asked again"
    # no terminal: the first line, without its line end; nothing at all: refused
    assert accounts.read_password(io.StringIO(NEW + "\r\nmore\n")) == NEW
    refused(accounts.read_password, None, contains="8")
    print("password: asked twice on a terminal (a mismatch refused), else stdin's first line  OK")


def test_become_owner_refusals():
    def fake(stat):
        return types.SimpleNamespace(
            geteuid=lambda: 0, stat=stat, setgroups=lambda g: None, setgid=lambda g: None,
            setuid=lambda u: (_ for _ in ()).throw(PermissionError(1, "Operation not permitted")))

    def missing(_p):
        raise FileNotFoundError(2, "No such file or directory")
    msg = refused(accounts.become_owner, "/srv/none", "linux", fake(missing),
                  contains="/srv/none does not exist")
    assert "as the user ser2netweb runs as" in msg, msg
    msg = refused(accounts.become_owner, "/srv/data", "linux",
                  fake(lambda p: types.SimpleNamespace(st_uid=10001, st_gid=10002)),
                  contains="cannot switch to uid 10001")
    assert "Operation not permitted" in msg, msg
    print("as root: a missing data directory, an owner that can't be become: refused  OK")


def test_apply_here_failures():
    with data_dir() as d:
        cfg = os.path.join(d, "config.json")
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write('{"users": [')     # cut off
        with open(cfg, encoding="utf-8") as fh:
            before = fh.read()
        refused(accounts.apply_here, {"action": "sign_out_all"}, cfg,
                contains=f"cannot read {cfg}")
        with open(cfg, encoding="utf-8") as fh:
            assert fh.read() == before, "left as it was"
        assert not os.path.exists(os.path.join(d, "audit.log")), "nothing audited"

        # config.json can't be replaced (here: a folder holds its name): refused, no
        # temporary file left behind
        os.remove(cfg)
        os.makedirs(os.path.join(cfg, "x"))
        refused(accounts.apply_here, {"action": "sign_out_all"}, cfg,
                contains=f"cannot write {cfg}")
        assert os.listdir(d) == ["config.json"], os.listdir(d)
        # a data directory that is a file: through the command line, exit code 1 and the
        # reason on stderr (no traceback)
        blocker = os.path.join(d, "not-a-folder")
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("x")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = accounts.main(types.SimpleNamespace(set_password=None, reload=False),
                                 os.path.join(blocker, "config.json"))
        assert code == 1 and err.getvalue().startswith("ser2netweb: ") and "not-a-folder" in \
            err.getvalue() and "Traceback" not in err.getvalue(), err.getvalue()
        with open(blocker, encoding="utf-8") as fh:
            assert fh.read() == "x"
    print("no instance: a config.json that is no JSON, a folder that can't be written: refused, "
          "nothing changed  OK")


def test_instance_without_the_lock():
    """/healthz answers but nobody holds the lock (a ser2netweb the lock can't reach): the
    request is handed over all the same, --reload too."""
    def check(_path, timeout=5.0):
        return True, "ok"

    with data_dir(admin_users()) as d:
        cfg = os.path.join(d, "config.json")
        answers = {"sign_out_all": (True, "every web UI session was signed out"),
                   "reload": (True, "config.json read again")}
        inst = Instance(d, lambda req: answers[req["action"]])
        try:
            with patched(accounts.healthcheck, check=check):
                out = accounts.submit({"action": "sign_out_all"}, cfg)
                assert out == "every web UI session was signed out (done by the running " \
                              "ser2netweb)", out
                out = accounts.reload_running(cfg)
                assert out == "config.json read again (done by the running ser2netweb)", out
                assert not datalock.holds(d), "the command lets the lock go"
                # an instance that refuses: its reason; one from before 2.9.0: named so
                answers["reload"] = (False, "config.json has an error: bad port")
                refused(accounts.reload_running, cfg, contains="config.json has an error: bad port")
                answers["reload"] = (False, "unknown request 'reload'")
                refused(accounts.reload_running, cfg, contains="older than 2.9.0")
        finally:
            inst.close()
        assert [r["action"] for r in inst.taken] == ["sign_out_all", "reload", "reload", "reload"]
        with open(cfg, encoding="utf-8") as fh:
            assert json.load(fh)["secret_key"] == "k" * 64, "the instance made the change, not the command"
        # --reload with nothing running at all: said so
        with patched(accounts.healthcheck, check=lambda _p, timeout=5.0: (False, "")):
            refused(accounts.reload_running, cfg, contains="is not running with")
    print("an instance without the lock but with /healthz: the change and --reload handed over; "
          "its refusal passed on, one before 2.9.0 named  OK")


def test_reload_while_a_command_is_busy():
    with data_dir(admin_users()) as d:
        cfg = os.path.join(d, "config.json")

        def busy(data, *, brief=False, wait=0.0):
            raise datalock.Held(data, 4242, brief=True)
        with patched(datalock, acquire=busy):
            msg = refused(accounts.reload_running, cfg, contains="run this again in a moment")
        assert "--set-password / --sign-out-all (process 4242)" in msg, msg
        assert not os.path.isdir(os.path.join(d, accounts.REQUEST_DIR)), "no request left"
    print("--reload while an account command holds the lock: run it again in a moment  OK")


def test_command_line_failures():
    args = types.SimpleNamespace(set_password="admin", reload=False)
    with data_dir(admin_users()) as d:
        cfg = os.path.join(d, "config.json")

        class GoneTerminal:
            def isatty(self):
                return False

            def readline(self):
                raise OSError(5, "Input/output error")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert accounts.main(args, cfg, stdin=GoneTerminal()) == 1
        assert err.getvalue().strip() == "ser2netweb: [Errno 5] Input/output error", err.getvalue()

        if os.name == "posix" and os.geteuid() != 0:
            os.chmod(d, 0)
            try:
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = accounts.main(args, cfg, stdin=io.StringIO(NEW + "\n"))
            finally:
                os.chmod(d, 0o700)
            assert code == 1 and f"no access to {d}" in err.getvalue(), err.getvalue()
            with open(cfg, encoding="utf-8") as fh:
                user = json.load(fh)["users"][0]
            assert verify_password(PW, user["password_hash"]), "unchanged"
        else:
            print("SKIP: a data directory without access needs a POSIX account other than root")
    print("command line: a terminal that went away, a data directory without access: exit 1 "
          "and why  OK")


def main():
    test_undo()
    test_request_folder_leftovers()
    test_wait_answer_after_taken()
    test_password_from_a_terminal()
    test_become_owner_refusals()
    test_apply_here_failures()
    test_instance_without_the_lock()
    test_reload_while_a_command_is_busy()
    test_command_line_failures()
    print("\nPASS: account commands (hand-over files, refusals, the command line)")


if __name__ == "__main__":
    main()
