"""Shared helpers for the end-to-end tests that boot a real ser2netweb server.

    from tests._server import Server, Browser, free_port
    with Server(config_dict) as srv:          # data dir in a temp folder, UI on 127.0.0.1
        b = Browser(srv.base)
        b.login("admin", "pw")
        status, headers, body = b.post("/settings/access", {...})

The server runs as a subprocess (`ser2netweb.py --no-bootstrap`) with SER2NETWEB_BIND_IP set,
like a Docker / headless boot, and logs to a file (never an unread pipe).
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, ROOT)


_GIVEN: set = set()  # the ports free_port() handed out in this process
# A claim in run_all's folder of ports (SER2NETWEB_TEST_PORTS) older than this belongs to
# a test file that has ended: run_all stops every file after its time limit (TEST_TIMEOUT,
# TIMEOUTS: 600 s at most).
CLAIM_S = 660


def _claimed(name: str) -> bool:
    """Claim the port `name` for this test file among the files run_all -j runs at the
    same time (the folder SER2NETWEB_TEST_PORTS they share; one file each, made with
    O_EXCL): False when another file running now has it. Linux hands out the ports of
    bind(("127.0.0.1", 0)) at random, so two files could be given the same free port and
    both bind it later. Always True outside run_all -j."""
    folder = os.environ.get("SER2NETWEB_TEST_PORTS")
    if not folder:
        return True
    path = os.path.join(folder, name)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        try:
            if time.time() - os.path.getmtime(path) > CLAIM_S:
                os.utime(path)
                return True
        except OSError:
            pass
        return False
    except OSError:  # (the folder is gone: run_all has ended)
        return True


def free_port() -> int:
    """A TCP port free on 127.0.0.1 right now, for a test's listener (never a fixed one: a
    port in the ephemeral range can be held by an earlier test's closed connection, in
    TIME_WAIT, and then refuses the bind). Never one handed out before in this process: a
    port a test only writes into a config (a mapping whose device is missing never binds
    it) is still free for the OS, which may give it again, and two mappings of the test
    then clash. Nor one that another test file run_all -j runs at the same time was given
    (_claimed)."""
    for _ in range(100):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        if port not in _GIVEN and _claimed(str(port)):
            break
    _GIVEN.add(port)
    return port


def free_udp_port(host: str = "127.0.0.1") -> int:
    """A UDP port free on ``host`` right now ("" for every address, as the cluster's
    discovery listens). A port free_port() found free for TCP may still be in use for UDP
    (by another program on Windows, where the server's SO_REUSEADDR then shares it). Not
    one another test file run_all -j runs at the same time was given (_claimed)."""
    for _ in range(100):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind((host, 0))
        port = s.getsockname()[1]
        s.close()
        if _claimed(f"udp-{port}"):
            break
    return port


def server_log(folder: str):
    """Open <folder>/server.log for a server a test spawns (stdout=..., stderr=STDOUT):
    its output goes to a file, never to an unread pipe, whose buffer (about 4 KB on Windows)
    fills up and then blocks the server's event loop at its next log line. Close this copy
    once the server runs (it has its own); show_log_on_failure(folder) in the test's finally
    prints the log's end when the test failed."""
    return open(os.path.join(folder, "server.log"), "wb")


def show_log_on_failure(folder: str) -> None:
    """Called in a finally: while an exception propagates, print the end of
    <folder>/server.log (server_log)."""
    if sys.exc_info()[0] is None:
        return
    try:
        with open(os.path.join(folder, "server.log"), "rb") as fh:
            tail = fh.read()[-3000:].decode("utf-8", "replace")
    except OSError:
        return
    print("--- server log (tail) ---\n" + tail)


def stop_listening(sock: socket.socket) -> None:
    """Close a listening socket another thread waits on in accept(). close() alone leaves it
    listening on Linux until that accept() returns: with one more client, which it would
    still serve. shutdown() wakes it first (elsewhere close() does, and shutdown() of a
    listening socket is an error)."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


def wait_port(port: int, timeout: float = 20) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            s.settimeout(0.3)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.2)
    return False


def wait_served(port: int, timeout: float = 20) -> bool:
    """Wait until the admin UI on 127.0.0.1:``port`` answers (anything, a close too: a TLS
    listener closes a plain request). Its port listens before the mappings start and is
    served only after, so this also means the mappings have started."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1) as s:
                s.settimeout(2)
                s.sendall(b"GET /healthz HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
                s.recv(1)
                return True
        except OSError:  # refused, reset, or no answer yet
            time.sleep(0.2)
    return False


def silent_tls_client(port: int, ctx, timeout: float = 5) -> socket.socket:
    """A TLS client that completes its handshake (``ctx``) with 127.0.0.1:``port`` and
    then neither reads nor answers anything, not even the server's close_notify. Returns
    the plain socket under it: ``closed_by_server`` tells when the server really let go."""
    import ssl

    raw = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = ctx.wrap_bio(incoming, outgoing)
    while True:
        try:
            tls.do_handshake()
            break
        except ssl.SSLWantReadError:
            raw.sendall(outgoing.read())
            data = raw.recv(65536)
            if not data:
                raise ConnectionError("closed during the TLS handshake") from None
            incoming.write(data)
    raw.sendall(outgoing.read())  # the client's last handshake message
    return raw


def closed_by_server(raw: socket.socket, seconds: float) -> float:
    """Seconds until the server closed the plain socket ``raw`` (whatever it sent before);
    raises AssertionError when it is still open after ``seconds``."""
    t0 = time.monotonic()
    while True:
        left = seconds - (time.monotonic() - t0)
        if left <= 0:
            raise AssertionError(f"the server kept the connection open past {seconds} s")
        raw.settimeout(left)
        try:
            if not raw.recv(65536):
                return time.monotonic() - t0
        except socket.timeout:
            continue  # checked at the top
        except OSError:  # reset
            return time.monotonic() - t0


# How long a server may take to stop before it counts as hanging: the product's own limits
# (ser2netweb/runtime.py: 5 s for the admin UI's answers, 20 s for the engine, 4 s for the
# traffic history) and a margin; test_harness.py compares them.
STOP_S = 40.0


class Server:
    def __init__(self, config: dict | None = None, data_dir: str | None = None, env=None,
                 script: str = "ser2netweb.py"):
        self.script = script  # (ser2net.py: the start script's name up to 2.9.x)
        self.tmp = tempfile.mkdtemp(prefix="s2n_e2e_")
        self.data = data_dir or os.path.join(self.tmp, "data")
        os.makedirs(self.data, exist_ok=True)
        self.config_path = os.path.join(self.data, "config.json")
        self.port = free_port()
        if config is not None:
            with open(self.config_path, "w", encoding="utf-8") as fh:
                json.dump(config, fh, indent=2)
        self.env = dict(os.environ, SER2NETWEB_BIND_IP="127.0.0.1", SER2NETWEB_PORT=str(self.port),
                        **(env or {}))
        self.base = f"http://127.0.0.1:{self.port}"

    def start(self, served: bool = True) -> "Server":
        """Start it and wait until the admin UI answers (its mappings have started then);
        served=False: only until its port takes a connection (whoever has it).

        A port free when free_port() gave it can be taken before the server binds it (by a
        test file running next to this one under run_all -j, or another program): the
        server then keeps trying, and what answers there is not this server. Seen that
        way, it is started again on another free port (self.port, self.base change; only
        with served=True, and while the port is the one it is given, SER2NETWEB_PORT)."""
        self.log_path = os.path.join(self.tmp, "server.log")
        for attempt in range(3):
            self._log = open(self.log_path, "wb")
            self.proc = subprocess.Popen(
                [sys.executable, self.script, "--no-bootstrap", "--data-dir", self.data],
                cwd=ROOT, env=self.env, stdin=subprocess.DEVNULL, stdout=self._log,
                stderr=subprocess.STDOUT)
            if not (wait_served(self.port) if served else wait_port(self.port)):
                raise AssertionError("server did not start:\n" + self.output()[-2000:])
            if (not served or self.env.get("SER2NETWEB_PORT") != str(self.port)
                    or attempt == 2 or not self._port_taken()):
                return self
            print(f"(_server: port {self.port} was taken by another process: started again "
                  "on another one)", flush=True)
            self.stop()
            self.port = free_port()
            self.env["SER2NETWEB_PORT"] = str(self.port)
            self.base = f"http://127.0.0.1:{self.port}"
        return self

    def _port_taken(self, wait: float = 20) -> bool:
        """The port answered: has another process got it? Yes once the server logs that its
        admin UI can't listen; no once it listens there itself (psutil: the process, or a
        child of it, as a venv's python.exe launcher on Windows starts) or after `wait`
        seconds; without psutil, from the log alone."""
        try:
            import psutil
        except ImportError:
            psutil = None
        end = time.monotonic() + wait
        while True:
            if "admin UI: " in (out := self.output()) and "cannot listen on" in out:
                return True
            if psutil is None:
                return False
            if self.proc.poll() is not None:  # (it ended: the caller sees that)
                return False
            try:
                proc = psutil.Process(self.proc.pid)
                family = [proc, *proc.children(recursive=True)]
            except psutil.Error:
                family = []
            for p in family:
                # (psutil before 6.0, requirements/min.pins': connections())
                listing = getattr(p, "net_connections", None) or p.connections
                try:
                    listening = [c for c in listing(kind="tcp") if c.status == psutil.CONN_LISTEN]
                except psutil.Error:  # (a child of it that ended meanwhile: not an answer)
                    continue
                if any(c.laddr and c.laddr.port == self.port for c in listening):
                    return False
            if time.monotonic() > end:
                return False
            time.sleep(0.1)

    def output(self) -> str:
        self._log.flush()
        with open(self.log_path, "rb") as fh:
            return fh.read().decode("utf-8", "replace")

    def saved_config(self) -> dict:
        # (Windows: while the server swaps config.json in with os.replace, opening it can
        # fail with "Permission denied" for a moment)
        for attempt in range(50):
            try:
                with open(self.config_path, encoding="utf-8") as fh:
                    return json.load(fh)
            except PermissionError:
                if attempt == 49:
                    raise
                time.sleep(0.02)
        raise AssertionError("unreachable")

    def live_config(self, browser: "Browser") -> dict:
        """saved_config() with the mappings and CAN buses that run in place of their
        defaults (a change of one is live until it is saved as default: ser2netweb/live.py),
        read through `browser`'s session (an operator or admin): the mappings export."""
        st, _h, body = browser.get("/settings/config/export")
        assert st == 200, (st, body[:300])
        live = json.loads(body)
        out = self.saved_config()
        out["mappings"] = live["mappings"]
        out.pop("can_buses", None)
        if live.get("can_buses"):
            out["can_buses"] = live["can_buses"]
        return out

    def stop(self) -> None:
        """Stop it (SIGTERM; Windows: ended at once). One that is still there after STOP_S is
        killed, which fails the test."""
        if getattr(self, "proc", None) is None:
            return
        self.proc.terminate()
        hung = False
        try:
            self.proc.wait(timeout=STOP_S)
        except subprocess.TimeoutExpired:
            hung = True
            self.proc.kill()
            self.proc.wait(timeout=10)
        self.proc = None
        tail = self.output()[-3000:] if hung else ""
        self._log.close()
        if hung:
            print(f"--- the server did not stop within {STOP_S:.0f} s; its log (tail) ---\n{tail}",
                  flush=True)
            if sys.exc_info()[0] is None:   # (else: the failure under way is the one to show)
                raise AssertionError(f"the server did not stop within {STOP_S:.0f} s of its "
                                     "SIGTERM (killed; its log is above)")

    def __enter__(self) -> "Server":
        try:
            self.start()
            if self.proc.poll() is not None:  # its port answered, but not this server
                raise AssertionError("server exited at start:\n" + self.output()[-2000:])
        except BaseException:
            self.__exit__()  # (a with block runs __exit__ only once __enter__ returned)
            raise
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.stop()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)


def refusal(body: str) -> str:
    """What a refused web UI answer says, for a test's failure message: the text of its
    first error banner (a form shown again with the reason), else the start of the body."""
    import html
    import re

    m = re.search(r'class="banner error"[^>]*>(.*?)</div>', body, re.S)
    return html.unescape(m.group(1)).strip() if m else body[:300]


def ui_cookie(name: str, port, scheme: str = "http", path: str = "/") -> str:
    """The name the web UI gives its cookie `name` (ser2net_session, ser2net_csrf, ...) at
    scheme://127.0.0.1:`port`: tagged by the port unless it is 8080, with __Host- over https
    (ser2netweb/web/proxy.cookie_name; test_cookie_names pins the scheme)."""
    from ser2netweb.web import proxy

    host = "127.0.0.1" + ("" if port is None else f":{port}")
    scope = {"type": "http", "scheme": scheme, "path": "/", "headers": [(b"host", host.encode())]}
    return proxy.cookie_name(scope, name, path)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Browser:
    """A cookie-keeping client that speaks the UI's CSRF scheme (form field + header)."""

    def __init__(self, base: str):
        self.base = base
        self.redirected: str | None = None
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar),
                                              _NoRedirect())

    def cookie(self, name: str):
        """The UI's cookie `name` under its name at this address (ui_cookie: ser2net_csrf ->
        ser2net_csrf_<tag> on a port other than 8080), else the jar's cookie `name`."""
        u = urllib.parse.urlsplit(self.base)
        names = (ui_cookie(name, u.port, u.scheme), name)
        return next((c for n in names for c in self.jar if c.name == n), None)

    def csrf(self) -> str:
        for page in ("/login", "/setup"):  # before first-run setup only /setup sets it
            if self.cookie("ser2net_csrf") is None:
                self.get(page)
        return self.cookie("ser2net_csrf").value

    def _open(self, req):
        try:
            r = self.op.open(req, timeout=20)
        except urllib.error.HTTPError as e:
            r = e
        body = r.read()
        # headers: an http.client.HTTPMessage (get / get_all, e.g. every Set-Cookie)
        return r.status if hasattr(r, "status") else r.code, r.headers, body

    def get(self, path: str, raw: bool = False):
        st, headers, body = self._open(urllib.request.Request(self.base + path))
        return st, headers, (body if raw else body.decode("utf-8", "replace"))

    def post(self, path: str, fields=None, files=None, htmx: bool = False, method: str = "POST",
             follow: bool = True):
        """A form post. A Settings form that did its work answers 303 to the Settings page
        (Post/Redirect/Get): with `follow`, that page is fetched, as a browser does, and its
        answer returned (`redirected`: the Location followed, else None)."""
        fields = dict(fields or {})
        fields.setdefault("_csrf", self.csrf())
        headers = {"X-CSRF-Token": self.csrf()}
        if htmx:
            headers["HX-Request"] = "true"
        if files:
            boundary = "s2nboundary7c1f"
            parts = []
            for k, v in fields.items():
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
            for k, (fname, content) in files.items():
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; '
                             f'filename="{fname}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()
                             + content + b"\r\n")
            data = b"".join(parts) + f"--{boundary}--\r\n".encode()
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        else:
            data = urllib.parse.urlencode(fields, doseq=True).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        st, h, body = self._open(urllib.request.Request(self.base + path, data=data,
                                                        headers=headers, method=method))
        self.redirected = None
        where = h.get("Location") or ""
        if follow and st == 303 and path.startswith("/settings") and where.startswith("/settings"):
            self.redirected = where
            return self.get(where.split("#", 1)[0])
        return st, h, body.decode("utf-8", "replace")

    def login(self, username: str, password: str) -> None:
        st, h, _ = self.post("/login", {"username": username, "password": password})
        assert st == 303 and h.get("Location") == "/", f"login as {username} failed ({st})"

    def setup(self, username: str = "admin", password: str = "admin-pass-1") -> None:
        st, _, _ = self.post("/setup", {"username": username, "password": password,
                                        "password2": password})
        assert st == 303, f"first-run setup failed ({st})"
