"""Updates in the web UI, the REST API and the LAN cluster (no real GitHub: a folder that
holds a release).

  * REST API: GET /api/v1/updates for any token (the status without the folder's path),
    POST /api/v1/updates for an admin token only (a viewer's refused by the guard, an
    operator's by the handler), a body that is no JSON object 400, 409 while the mode is
    off; "Check now" at most once a minute; both in openapi.json and in info's features;
  * Settings -> Updates: admins only (the section and its forms), a refused form shown
    again with what was sent, a saved one in config.json, "Check now" with what it found;
  * the dashboard's banner: admins see the new release, its notes link (GitHub's page, not
    one the manifest names) and the commands for this kind of installation; operators
    don't; a refused release is said as such;
  * how each kind of installation is updated (source, Docker, standalone Windows / Linux,
    .deb / .rpm with or without the repository, AUR, pip, pipx, Homebrew, snap, winget,
    Scoop, Chocolatey, a distribution's package), in Turkish too; the file each one needs;
  * the cluster: caps "updates", "updates" in /api/cluster/local, the fleet view's nodes
    table with each node's version and update state (an older node's: a dash).

Run: python3 tests/updates/test_update_ui.py
"""
import json
import os
import re
import shutil
import tempfile

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies, header
from tests._fake_github import release_files

from ser2netweb import __version__, i18n, layout
from ser2netweb.updates import MANIFEST, SUMS, howto
from ser2netweb.updates.version import parse as parse_v
from ser2netweb.web import auth
from ser2netweb.web.routes.cluster import NODE_CAPS, node_updates

V = parse_v(__version__)
MINOR = f"{V.major}.{V.minor + 1}.0"
PW = "updates-ui-pass-1"
CSRF = "updates-ui-csrf"
TOKENS = {role: f"s2n_{role}_token_for_the_update_tests" for role in ("viewer", "operator", "admin")}


def _mirror(tmp: str, version: str) -> str:
    folder = os.path.join(tmp, "share", "ser2netweb")
    os.makedirs(folder)
    files, manifest, sums = release_files(version)
    for name, data in {**files, MANIFEST: manifest, SUMS: sums}.items():
        with open(os.path.join(folder, name), "wb") as fh:
            fh.write(data)
    return folder


def _config(folder: str, mode: str = "notify", **extra) -> dict:
    return {
        "users": [{"username": u, "password_hash": auth.hash_password(PW), "role": r,
                   "pwd_version": 1} for u, r in (("admin", "admin"), ("op", "operator"))],
        "api_tokens": [{"id": f"{i:016x}", "name": role, "sha256": auth.hash_token(raw),
                        "role": role, "created": 1700000000, "expires": 0}
                       for i, (role, raw) in enumerate(TOKENS.items(), 1)],
        "updates": {"mode": mode, "sources": [{"kind": "folder", "path": folder}],
                    "require_github_match": False},
        **extra}


def _sign_in(a: App, user: str) -> str:
    st, h, _ = a.call("POST", "/login", fields={"username": user, "password": PW, "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, st
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def _api(a: App, method: str, role: str, body=None, raw: bytes | None = None):
    headers = {"Authorization": f"Bearer {TOKENS[role]}"}
    if raw is not None:
        headers.update({"Content-Type": "application/json", "Content-Length": str(len(raw))})
        a_call = a.loop.run_until_complete
        return a_call(_raw(a, method, headers, raw))
    st, _h, text = a.call(method, "/api/v1/updates", headers=headers, json_body=body)
    return st, json.loads(text) if text.strip().startswith("{") else text


async def _raw(a: App, method: str, headers: dict, raw: bytes):
    # a body that is not JSON: App.call sends JSON or a form; this sends the bytes as they are
    from tests._asgi import _headers
    hdrs = [(b"host", b"127.0.0.1:8080")] + _headers(headers)
    out = {"status": 0, "body": b""}
    sent = [False]

    async def receive():
        if not sent[0]:
            sent[0] = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": method, "scheme": "http", "path": "/api/v1/updates",
             "raw_path": b"/api/v1/updates", "query_string": b"", "root_path": "",
             "headers": hdrs, "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8080)}
    await a.app(scope, receive, send)
    return out["status"], json.loads(out["body"])


def _holds(doc, path):
    """Whether a text of `doc` has `path` (as JSON writes both: a Windows path's backslashes
    are doubled there)."""
    return json.dumps(path)[1:-1] in json.dumps(doc)


def test_api_and_pages():
    with tempfile.TemporaryDirectory() as tmp:
        folder = _mirror(tmp, MINOR)
        with App(_config(folder)) as a:
            st, out = _api(a, "GET", "viewer")
            assert st == 200 and out["state"] == "pending" and out["mode"] == "notify", out
            assert out["current"] == __version__
            st, out = _api(a, "POST", "viewer", {})
            assert st == 403 and out["error"] == "forbidden", (st, out)
            st, out = _api(a, "POST", "operator", {})
            assert st == 403 and "admin token" in out["detail"], (st, out)
            st, out = _api(a, "POST", "admin", raw=b"not json")
            assert st == 400 and out["error"] == "invalid_json", (st, out)
            st, out = _api(a, "POST", "admin", raw=b"[1]")
            assert st == 400, (st, out)
            st, out = _api(a, "POST", "admin")
            assert st == 200 and out["checked"] is True and out["state"] == "available", out
            assert out["latest"]["version"] == MINOR and out["source"] == "folder", out
            st, again = _api(a, "POST", "admin", {})
            assert st == 200 and again["checked"] is False, "at most once a minute"
            st, out = _api(a, "GET", "viewer")
            assert out["state"] == "available" and out["how"]["label"], out
            assert not _holds(out, folder), "no folder path for any token"
            # nor where this installation is (the commands are whole for an admin token)
            root = os.path.dirname(layout.PACKAGE_DIR)
            for kind in (layout.PIP, layout.SOURCE, layout.STANDALONE):
                real = howto.howto
                howto.howto = lambda version, kind=kind, **kw: real(version, kind, **kw)
                try:
                    how = {role: _api(a, "GET", role)[1]["how"] for role in ("viewer", "admin")}
                finally:
                    howto.howto = real
                for place in (root, sys.executable):
                    assert not _holds(how["viewer"], place), how
                assert how["viewer"]["kind"] == kind and any(
                    _holds(how["admin"], p) for p in (root, sys.executable)), how
            assert any(r["action"] == "update_check" and r["user"] == "api-token:admin"
                       for r in a.state.read_audit())
            st, _h, info = a.call("GET", "/api/v1/info",
                                  headers={"Authorization": f"Bearer {TOKENS['viewer']}"})
            info = json.loads(info)
            assert "updates" in info["features"] and info["api"] == "1.14.0", info
            st, _h, spec = a.call("GET", "/api/v1/openapi.json")
            spec = json.loads(spec)
            assert set(spec["paths"]["/updates"]) == {"get", "post"}
            assert "UpdateStatus" in spec["components"]["schemas"]

            # the dashboard: the banner for admins only
            admin, op = _sign_in(a, "admin"), _sign_in(a, "op")
            st, _h, page = a.call("GET", "/", headers={"Cookie": admin})
            assert st == 200 and 'id="update-banner"' in page, page[:500]
            banner = page.split('id="update-banner"', 1)[1].split("Settings → Updates", 1)[0]
            assert f"ser2netweb {MINOR} is available" in banner and "a minor release" in banner
            assert (f'href="https://github.com/haliskilic/ser2netweb/releases/tag/v{MINOR}"'
                    in banner), banner
            how = howto.howto(MINOR)   # (this test's own kind of installation)
            assert f"How to update this installation ({how.label}):" in banner, banner
            for i, command in enumerate(how.commands, 1):
                assert (f'<code class="mono token-box" id="update-cmd-{i}">{command}</code>'
                        in banner), banner
            st, _h, page = a.call("GET", "/", headers={"Cookie": op})
            assert st == 200 and 'id="update-banner"' not in page

            # Settings -> Updates: admins only
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": op})
            assert st == 200 and 'id="updates"' not in page and "/settings/updates" not in page
            st, _h, text = a.call("POST", "/settings/updates", headers={"Cookie": op},
                                  fields={"_csrf": CSRF, "updates_mode": "off"})
            assert st == 403 and "admin" in text, (st, text)
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
            section = page.split('id="updates"', 1)[1].split("</section>", 1)[0]
            assert f"ser2netweb {MINOR} is available" in section and folder in section
            assert 'action="/settings/updates/check"' in section
            # (a command is no token: the API token's box stays the first `token-box">`)
            assert 'token-box">' not in section
            assert 'name="updates_day_sat" checked' in section
            # a refused form: shown again with what was sent, nothing saved
            bad = {"_csrf": CSRF, "updates_mode": "notify", "updates_check_every_h": "24",
                   "updates_sources": "github\nfolder relative/path", "updates_start": "02:00",
                   "updates_length_min": "60", "updates_day_mon": "on",
                   "updates_require_github_match": "on"}
            st, _h, page = a.call("POST", "/settings/updates", headers={"Cookie": admin},
                                  fields=bad)
            assert st == 400 and "is not an absolute path" in page, page[-600:]
            assert "folder relative/path</textarea>" in page
            assert a.state.config.updates.sources[0].path == folder, "nothing saved"
            good = dict(bad, updates_sources=f"folder {folder}\ngithub", updates_check_every_h="6",
                        then="check")
            del good["updates_require_github_match"]
            st, h, _ = a.call("POST", "/settings/updates", headers={"Cookie": admin}, fields=good)
            assert st == 303 and header(h, "location") == "/settings#updates", st
            u = a.state.store.load().updates
            assert [s.kind for s in u.sources] == ["folder", "github"] and u.check_every_h == 6
            assert u.window.days == ["mon"] and u.require_github_match is False, u
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
            assert "Update settings saved." in page and "Checked less than a minute ago" in page
            # a folder of another system (a configuration copied over): not used, said on
            # the page, and kept in config.json when the form is saved again
            other = "C:\\updates" if os.name != "nt" else "/srv/updates"
            a.state.config.updates.elsewhere = [{"kind": "folder", "path": other}]
            a.loop.run_until_complete(a.state.write_config())
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
            assert 'id="update-elsewhere"' in page and other in page.split(
                'id="update-elsewhere"', 1)[1].split("</div>", 1)[0], page[-800:]
            st, h, _ = a.call("POST", "/settings/updates", headers={"Cookie": admin},
                              fields=dict(good, then="", updates_check_every_h="12"))
            assert st == 303, st
            u = a.state.store.load().updates
            assert u.elsewhere == [{"kind": "folder", "path": other}] and \
                u.check_every_h == 12, u
            assert [s.kind for s in u.sources] == ["folder", "github"], u
            a.state.updates._manual_at = 0.0
            st, h, _ = a.call("POST", "/settings/updates/check", headers={"Cookie": admin},
                              fields={"_csrf": CSRF})
            assert st == 303, st
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
            assert f"Checked: ser2netweb {MINOR} is available." in page
            # in Turkish
            st, _h, page = a.call("GET", "/settings", headers={
                "Cookie": admin + "; ser2net_lang=tr"})
            assert f"ser2netweb {MINOR} çıktı" in page and "Güncellemeler" in page
            # off: nothing is checked, the API says so
            off = dict(good, updates_mode="off")
            del off["then"]
            st, _h, _ = a.call("POST", "/settings/updates", headers={"Cookie": admin}, fields=off)
            assert st == 303
            st, out = _api(a, "POST", "admin", {})
            assert st == 409 and out["error"] == "updates_off", out
            assert _api(a, "GET", "viewer")[1] == {"mode": "off", "current": __version__,
                                                   "state": "off", "ring": "main", "ring_wait_days": 0}
            st, _h, page = a.call("GET", "/", headers={"Cookie": admin})
            assert 'id="update-banner"' not in page, "off: no banner"
            st, h, _ = a.call("POST", "/settings/updates/check", headers={"Cookie": admin},
                              fields={"_csrf": CSRF})
            st, _h, page = a.call("GET", "/settings", headers={"Cookie": admin})
            assert "Updates are off: nothing is checked." in page
    print("REST API: GET for any token (no folder path), POST for an admin token only, 400 / "
          "409, once a minute, in openapi.json and info; the dashboard banner for admins; "
          "Settings -> Updates for admins, a refused form refilled, a saved one, Check now, "
          "Turkish  OK")


def test_rejected_banner():
    with tempfile.TemporaryDirectory() as tmp:
        folder = _mirror(tmp, MINOR)
        wheel = next(n for n in os.listdir(folder) if n.endswith(".whl"))
        with open(os.path.join(folder, SUMS), encoding="utf-8") as fh:
            sums = fh.read()
        sums = re.sub(rf"^[0-9a-f]{{64}}  {re.escape(wheel)}$", "0" * 64 + "  " + wheel, sums,
                      flags=re.M)
        with open(os.path.join(folder, SUMS), "w", encoding="utf-8") as fh:
            fh.write(sums)
        with App(_config(folder)) as a:
            st, out = _api(a, "POST", "admin", {})
            assert out["state"] == "rejected", out
            admin = _sign_in(a, "admin")
            st, _h, page = a.call("GET", "/", headers={"Cookie": admin})
            banner = page.split('id="update-banner"', 1)[1].split("Settings → Updates", 1)[0]
            assert "banner error" in page.split('id="update-banner"', 1)[0][-80:]
            assert f"ser2netweb {MINOR} was found, but its files" in banner
            assert "How to update" not in banner and wheel in banner, banner
            assert any("WARNING: updates:" in line and "not offered" in line for line in a.lines)
    print("a release whose files don't match: an error banner saying why, no commands; a "
          "WARNING in the log  OK")


def test_howto_per_kind():
    def root_with(*paths):
        r = tempfile.mkdtemp(prefix="s2n-root-")
        for p in paths:
            full = os.path.join(r, p)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            if p.endswith("/"):
                os.makedirs(full, exist_ok=True)
            else:
                open(full, "w").close()
        return r
    v = "9.9.9"
    roots = []
    try:
        plain = root_with()
        deb = root_with("var/lib/dpkg/info/ser2netweb.list")
        apt = root_with("var/lib/dpkg/info/ser2netweb.list",
                        "etc/apt/sources.list.d/ser2netweb.sources")
        dnf = root_with("etc/yum.repos.d/ser2netweb.repo")
        zypper = root_with("etc/zypp/repos.d/ser2netweb.repo")
        aur = root_with("usr/share/licenses/ser2netweb-bin/")
        docker = root_with(".dockerenv")
        roots += [plain, deb, apt, dnf, zypper, aur, docker]
        checkout = tempfile.mkdtemp(prefix="s2n-src-")
        roots.append(checkout)
        unpacked = howto.howto(v, layout.SOURCE, app_dir=checkout, root=plain)
        assert "Unpack the source of v9.9.9" in unpacked.steps[0] and not unpacked.commands
        cases = [
            # (kind, keyword arguments, words in the steps, the commands)
            (howto.DOCKER, {}, "docker pull ghcr.io/haliskilic/ser2netweb:9.9.9",
             ["docker compose pull", "docker compose up -d"]),
            (layout.STANDALONE, {"platform": "win32", "service_name": "ser2netweb"},
             "updates the service in place", ["ser2netweb-windows-x64.exe --install-service"]),
            (layout.STANDALONE, {"platform": "win32", "service_name": "line2"}, "elevated",
             ["ser2netweb-windows-x64.exe --install-service --service-name line2"]),
            (layout.STANDALONE, {"platform": "win32", "executable": "C:\\tools\\s2n.exe"},
             "in place of C:\\tools\\s2n.exe", []),
            (layout.STANDALONE, {"platform": "linux", "machine": "aarch64",
                                 "executable": "/usr/local/bin/ser2netweb"},
             "ser2netweb-linux-arm64, ser2netweb-standalone.service",
             ["sudo sh ser2netweb-install.sh"]),
            (layout.STANDALONE, {"platform": "linux", "machine": "x86_64",
                                 "executable": "/opt/s2n/ser2netweb-linux-x64"},
             "Download ser2netweb-linux-x64 of v9.9.9", []),
            (layout.PACKAGE, {"root": apt, "machine": "x86_64"}, "repository",
             ["sudo apt update", "sudo apt install --only-upgrade ser2netweb"]),
            (layout.PACKAGE, {"root": deb, "machine": "aarch64"}, "ser2netweb_9.9.9_arm64.deb",
             ["sudo apt install ./ser2netweb_9.9.9_arm64.deb"]),
            (layout.PACKAGE, {"root": dnf, "machine": "x86_64"}, "repository",
             ["sudo dnf upgrade ser2netweb"]),
            (layout.PACKAGE, {"root": zypper, "machine": "x86_64"}, "repository",
             ["sudo zypper refresh", "sudo zypper update ser2netweb"]),
            (layout.PACKAGE, {"root": plain, "machine": "x86_64"}, "ser2netweb-9.9.9-1.x86_64.rpm",
             ["sudo dnf install ./ser2netweb-9.9.9-1.x86_64.rpm"]),
            (layout.PACKAGE, {"root": aur}, "AUR package",
             ["yay -Syu ser2netweb-bin", "sudo systemctl try-restart ser2netweb"]),
            (layout.PIP, {"prefix": "/home/u/.local/share/pipx/venvs/ser2netweb"}, "environment",
             ["pipx upgrade ser2netweb"]),
            (layout.PIP, {"prefix": "/srv/venv", "executable": "/srv/venv/bin/python"},
             "Then restart", ["/srv/venv/bin/python -m pip install --upgrade ser2netweb"]),
            # (a path with a space is one word of the command)
            (layout.PIP, {"prefix": "/opt/my tools/venv", "platform": "linux",
                          "executable": "/opt/my tools/venv/bin/python"}, "Then restart",
             ["'/opt/my tools/venv/bin/python' -m pip install --upgrade ser2netweb"]),
            (layout.PIP, {"prefix": "C:\\Program Files\\s2n", "platform": "win32",
                          "executable": "C:\\Program Files\\s2n\\Scripts\\python.exe"},
             "Then restart",
             ['"C:\\Program Files\\s2n\\Scripts\\python.exe" -m pip install --upgrade '
              'ser2netweb']),
            (layout.HOMEBREW, {}, "formula",
             ["brew upgrade ser2netweb", "brew services restart ser2netweb"]),
            (layout.SNAP, {}, "Snaps update themselves", ["sudo snap refresh ser2netweb"]),
            (layout.WINGET, {"service_name": "ser2netweb"}, "--install-service again",
             ["winget upgrade haliskilic.ser2netweb"]),
            (layout.SCOOP, {}, "Upgrade the package", ["scoop update ser2netweb"]),
            (layout.CHOCOLATEY, {}, "elevated prompt", ["choco upgrade ser2netweb"]),
            (layout.DISTRO, {"distribution": "Debian"}, "Debian’s package manager", []),
        ]
        os.makedirs(os.path.join(checkout, ".git"))
        cases.append((layout.SOURCE, {"app_dir": checkout, "root": plain},
                      "Fetch the new release", [f"git -C {checkout} pull --ff-only"]))
        for kind, kw, words, commands in cases:
            h = howto.howto(v, kind, **kw)
            text = " ".join(h.steps)
            assert words in text, (kind, kw, text)
            assert h.commands == commands, (kind, kw, h.commands)
            assert h.label and h.guide.startswith("https://github.com/haliskilic/ser2netweb/"), h
        assert howto.install_kind(layout.SOURCE, root=docker) == howto.DOCKER
        assert howto.install_kind(layout.SOURCE, root=plain) == layout.SOURCE
        assert howto.install_kind(layout.PIP, root=docker) == layout.PIP
        token = i18n.set_language("tr")
        try:
            h = howto.howto(v, layout.HOMEBREW)
            assert h.label == "Homebrew formülü" and "Formülü yükselt" in h.steps[0], h
        finally:
            i18n.reset(token)
        # the file each kind needs (its attestation is looked up; a folder must hold it)
        for kind, kw, key in (
                (layout.STANDALONE, {"platform": "win32"}, "windows-x64"),
                (layout.WINGET, {"platform": "win32"}, "windows-x64"),
                (layout.STANDALONE, {"platform": "linux", "machine": "x86_64"}, "linux-x64"),
                (layout.SNAP, {"platform": "linux", "machine": "aarch64"}, "linux-arm64"),
                (layout.STANDALONE, {"platform": "darwin", "machine": "arm64"}, None),
                (layout.PACKAGE, {"root": deb, "machine": "x86_64"}, "deb-amd64"),
                (layout.PACKAGE, {"root": plain, "machine": "aarch64"}, "rpm-aarch64"),
                (layout.PACKAGE, {"root": aur, "machine": "x86_64"}, "deb-amd64"),
                (layout.PIP, {}, "wheel"), (layout.HOMEBREW, {}, "wheel"),
                (layout.DISTRO, {}, "wheel"), (layout.SOURCE, {}, "sdist"),
                (howto.DOCKER, {}, None)):
            assert howto.asset_key(kind, **kw) == key, (kind, kw)
    finally:
        for r in roots:
            shutil.rmtree(r, ignore_errors=True)
    print("how to update each kind of installation: source (git or unpacked), Docker, the "
          "Windows exe (service or not), the Linux binary (install script or not), .deb / .rpm "
          "(repository or file), AUR, pip / pipx, Homebrew, snap, winget, Scoop, Chocolatey, "
          "a distribution's package; in Turkish; the file each one needs  OK")


def test_cluster():
    assert "updates" in NODE_CAPS
    assert node_updates(None) == {} and node_updates("x") == {}
    got = node_updates({"mode": "notify", "state": "available", "latest": "9.9.9",
                        "kind": "major", "checked_at": 1, "x": "<b>"})
    assert {k: got[k] for k in ("mode", "state", "latest", "kind")} == {
        "mode": "notify", "state": "available", "latest": "9.9.9", "kind": "major"}, got
    assert "x" not in got and "checked_at" not in got, got   # (the rollout's keys: tests/
    # test_cluster_rollout_routes.py)
    with tempfile.TemporaryDirectory() as tmp:
        folder = _mirror(tmp, MINOR)
        key = "k" * 32
        with App(_config(folder, cluster={"enabled": True, "key": key, "discovery": False})) as a:
            st, _h, body = a.call("GET", "/api/cluster/local", headers={"X-Cluster-Key": key})
            data = json.loads(body)
            assert st == 200 and "updates" in data["caps"], data
            assert data["updates"]["state"] == "pending" and data["version"] == __version__
            _api(a, "POST", "admin", {})
            data = json.loads(a.call("GET", "/api/cluster/local",
                                     headers={"X-Cluster-Key": key})[2])
            assert data["updates"]["state"] == "available" and data["updates"]["latest"] == MINOR
            assert data["updates"]["kind"] == "minor" and folder not in body
            admin = _sign_in(a, "admin")
            st, _h, page = a.call("GET", "/api/cluster/status", headers={"Cookie": admin})
            assert st == 200 and 'class="grid list cluster-nodes stackable"' in page, page[:800]
            nodes = page.split("cluster-nodes", 1)[1].split("</table>", 1)[0]
            assert f">{__version__}</td>" in nodes and f"{MINOR} available" in nodes, nodes
    from ser2netweb.web.server import make_templates
    tpl = make_templates().env.get_template("_cluster_body.html")
    out = tpl.render(nodes=[
        {"name": "old", "self": False, "online": True, "addr": "10.0.0.2:8080", "ip": "10.0.0.2",
         "port": 8080, "version": "3.1.0", "mappings": [], "caps": frozenset({"control"})},
        {"name": "new", "self": False, "online": True, "addr": "10.0.0.3:8080", "ip": "10.0.0.3",
         "port": 8080, "version": MINOR, "mappings": [], "caps": frozenset(NODE_CAPS),
         "updates": {"state": "rejected", "latest": "9.9.9"}},
        {"name": "gone", "self": False, "online": False, "addr": "10.0.0.4:8080",
         "ip": "10.0.0.4", "port": 8080, "mappings": []}], can_edit=False)
    nodes = out.split("cluster-nodes", 1)[1].split("</table>", 1)[0]
    rows = re.findall(r"<tr>(.*?)</tr>", nodes, re.S)[1:]
    assert ">3.1.0<" in rows[0] and '<span class="muted">—</span></td>' in rows[0], rows[0]
    assert "9.9.9 refused" in rows[1] and rows[2].count("—") == 3, rows
    print("cluster: caps updates, the update state in /api/cluster/local (no folder path), "
          "the fleet view's version and update columns; an older node's a dash  OK")


def main():
    test_api_and_pages()
    test_rejected_banner()
    test_howto_per_kind()
    test_cluster()
    print("\nPASS: updates in the web UI, the REST API and the cluster")


if __name__ == "__main__":
    main()
