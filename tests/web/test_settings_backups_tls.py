"""Settings forms of the admin TLS, the mappings import and the configuration backups,
when they change nothing or do more than the usual (tests/_asgi.App, no server):
  * admin TLS: files that exist but don't load are refused; a generated or uploaded pair
    whose save fails, or that can't be stored, is not set up;
  * the mappings import: an unreadable file (the preview and the one-step form of 2.7),
    an unknown mode, an operator's import leaves the CAN buses out, another user's
    preview, previews expire and at most 20 are kept;
  * the backups: an unreadable one (restore, preview, mappings only), a restore that
    turns the cluster off (its key is not restored), names the address of the next
    start, or would leave no admin; delete / remove-account failures, a reload of a
    config.json that does not load; the preview's notes and the helpers that describe a
    restore; a backup of one mapping and one account is listed in the singular;
  * the REST API token section says which role the first token has.

Run: python3 tests/web/test_settings_backups_tls.py
"""
import html
import json
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header
from tests._optional import need
from tests.web.test_settings_refusals import (CSRF, DISK_FULL, HASH, Ui, _no_space, done, flash,
                                              refused, start, users)

from ser2netweb.config import AppConfig, ConfigError, HistorySettings
from ser2netweb.web.routes import settings as settings_routes


def test_admin_tls_files_that_do_not_load() -> None:
    with App({"users": users()}) as a:
        start(a)
        ui = Ui(a)
        cert, key = (os.path.join(a.tmp, n) for n in ("cert.pem", "key.pem"))
        for path in (cert, key):
            with open(path, "w", encoding="ascii") as fh:
                fh.write("-----BEGIN CERTIFICATE-----\nnot base64 at all\n"
                         "-----END CERTIFICATE-----\n")
        refused(ui.post("/settings/tls", {"tls_cert": cert, "tls_key": key}),
                "The TLS certificate and key could not be loaded:")
        assert a.state.config.admin_ui.tls_cert == ""
        # generated, but the save fails: said so, nothing set up
        if need("cryptography", what="a generated certificate whose save fails"):
            with mock.patch.object(a.state, "asave", _no_space):
                refused(ui.post("/settings/tls/generate"),
                        "The certificate was generated, but not set up: " + DISK_FULL)
            assert a.state.config.admin_ui.tls_cert == ""
            assert os.path.isfile(os.path.join(a.state.data_dir, "tls", "cert.pem"))
    print("admin TLS: files that exist but don't load are refused; a generated pair whose "
          "save fails is not set up  OK")


def test_tls_upload_failures() -> None:
    if not need("cryptography", what="admin TLS uploads"):
        return
    from tests._pki import TestCA
    with App({"users": users()}) as a:
        start(a)
        ca = TestCA(a.tmp)
        cert, key = ca.issue(a.tmp, "ui", ["127.0.0.1"])
        files = {}
        for field, path in (("cert_file", cert), ("key_file", key)):
            with open(path, "rb") as fh:
                files[field] = (os.path.basename(path), fh.read())

        def upload():
            boundary = "refusalsboundary1"
            parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="_csrf"\r\n\r\n'
                     f'{CSRF}\r\n'.encode()]
            for k, (fname, content) in files.items():
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; '
                             f'filename="{fname}"\r\nContent-Type: application/octet-stream'
                             f'\r\n\r\n'.encode() + content + b"\r\n")
            body = b"".join(parts) + f"--{boundary}--\r\n".encode()
            st, h, text = a.call("POST", "/settings/tls/upload", raw_body=body, headers={
                **Ui(a).headers(), "Content-Type": f"multipart/form-data; boundary={boundary}"})
            return st, h, html.unescape(text)

        from ser2netweb.web import tlsupload
        with mock.patch.object(tlsupload, "store", side_effect=OSError(28, "No space left")):
            refused(upload(), "The uploaded files could not be stored:")
        with mock.patch.object(a.state, "asave", _no_space):
            refused(upload(), "The files were uploaded, but not set up: " + DISK_FULL)
        assert a.state.config.admin_ui.tls_cert == ""
        st, _h, _b = upload()
        assert st in (200, 303) and a.state.config.admin_ui.tls_cert.endswith(".pem"), st
    print("admin TLS upload: files that can't be stored, a save that fails: nothing set up; "
          "then set  OK")


# ---------------------------------------------------------------- import
def test_import_paths() -> None:
    bus = {"id": "bus1", "name": "Bus 1", "adapter": {"backend": "sim", "channel": "sim0"}}
    mapping = {"id": "imp1", "name": "Imported", "enabled": False,
               "serial": {"port": "/dev/ttyS9"},
               "network": {"mode": "server", "bind_ip": "127.0.0.1", "port": 47011}}
    doc = json.dumps({"version": 1, "mappings": [mapping], "can_buses": [bus]})
    with App({"users": users()}) as a:
        start(a)
        admin, op = Ui(a), Ui(a, "op")

        def post_file(ui: Ui, content: bytes, **fields):
            boundary = "importboundary7"
            parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'
                     f'{v}\r\n'.encode() for k, v in {"_csrf": CSRF, **fields}.items()]
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                         f'filename="m.json"\r\nContent-Type: application/json\r\n\r\n'.encode()
                         + content + b"\r\n")
            body = b"".join(parts) + f"--{boundary}--\r\n".encode()
            st, h, text = a.call("POST", "/settings/config/import", raw_body=body, headers={
                **ui.headers(), "Content-Type": f"multipart/form-data; boundary={boundary}"})
            return st, h, html.unescape(text)

        # a file that is no mappings file: the 2.7 one-step form answers the page (200)
        st, _h, body = post_file(admin, b"{not json")
        assert st == 200 and "Import failed:" in body, (st, body[:300])
        refused(post_file(admin, b"{not json", step="preview"), "Import failed:")
        refused(post_file(admin, doc.encode(), step="preview", mode="sideways"),
                "Unknown import mode.")
        # an operator's preview leaves the CAN buses out (only an admin makes one)
        st, h, _b = post_file(op, doc.encode(), step="preview", mode="merge")
        assert st == 303 and "import=" in header(h, "location"), (st, h)
        token = header(h, "location").split("import=")[1].split("#")[0]
        item = a.state.pending_imports[token]
        plan = item["plan"]
        assert not plan.can_buses and len(plan.mappings) == 1 and \
            "The file's CAN buses are left out: only an admin can import CAN buses." \
            in plan.warnings, plan.warnings
        refused(op.post("/settings/config/import/apply", {"token": token, "mode": "sideways"}),
                "Unknown import mode.")
        # another user's preview, or none: expired
        refused(admin.post("/settings/config/import/apply", {"token": token, "mode": "merge"}),
                "This import preview has expired.")
        st, _h, body = admin.get(f"/settings?import={token}")
        assert st == 200 and "This import preview has expired." in body
        # previews that are old are dropped, and at most 20 are kept
        a.state.pending_imports[token]["created"] -= settings_routes.FLASH_TTL_S * 100
        for _ in range(22):
            st, h, _b = post_file(op, doc.encode(), step="preview", mode="replace")
            assert st == 303
        assert token not in a.state.pending_imports
        assert len(a.state.pending_imports) == 20, len(a.state.pending_imports)
        newest = header(h, "location").split("import=")[1].split("#")[0]
        done(op.post("/settings/config/import/apply", {"token": newest, "mode": "replace"}),
             "import")
        assert [m.name for m in a.state.config.mappings] == ["Imported"]
        assert a.state.config.can_buses == []
    print("import: an unreadable file (both forms), unknown modes, an operator's import "
          "without CAN buses, another user's preview, expiry and the cap of 20  OK")


# ---------------------------------------------------------------- backups
def _write_backup(a: App, name: str, text: str) -> None:
    os.makedirs(a.state.store.backup_dir, exist_ok=True)
    with open(os.path.join(a.state.store.backup_dir, name), "w", encoding="utf-8") as fh:
        fh.write(text)


def test_backup_paths() -> None:
    with App({"users": users()}) as a:
        start(a)
        ui = Ui(a)
        # unreadable backups: the preview, a restore, the mappings only
        _write_backup(a, "config-20260101T000000Z.json", "{\"mappings\": [")
        _write_backup(a, "config-20260102T000000Z.json", "[1, 2]")
        st, _h, body = ui.get("/settings?restore=config-20260101T000000Z.json")
        assert st == 200 and "Could not read the backup: it is not valid JSON (line 1" in body
        refused(ui.post("/settings/backups/restore", {"name": "config-20260102T000000Z.json"}),
                "Could not read the backup: it is not a ser2netweb configuration")
        refused(ui.post("/settings/backups/restore-mappings", {"name": "config-nope.json"}),
                "Could not read the backup:")
        # an edit kept as it was, in another encoding: its download says so
        with open(os.path.join(a.state.store.backup_dir, "config-20260105T000000Z.json"),
                  "wb") as fh:
            fh.write('{"mappings": []}'.encode("utf-16"))
        refused(ui.get("/settings/backups/config-20260105T000000Z.json"),
                "Could not read the backup: it is not UTF-8 text", 422)
        refused(ui.get("/settings/backups/config-20250101T000000Z.json"), "No such backup.", 404)
        # a backup whose cluster key is not restored: the cluster stays off
        backup = a.state.config.to_dict()
        backup["cluster"] = {"enabled": True, "key": "the-backup-cluster-key-1"}
        backup["admin_ui"]["port"] = 18089
        _write_backup(a, "config-20260103T000000Z.json", json.dumps(backup))
        a.state.admin_served = ("127.0.0.1", 8080)   # (where this UI listens now)
        a.state.store.replaced_edit = {"edited": time.time() - 60, "saved": time.time(),
                                       "backup": "config-20260103T000000Z.json"}
        done(ui.post("/settings/backups/restore", {"name": "config-20260103T000000Z.json"}),
             "backups")
        page = flash(ui)
        assert "The cluster stays off: this backup had it on, but its key was not restored." \
            in page, page[:2000]
        assert "Its admin UI address" in page and ":18089 takes effect at the next start" in page
        assert a.state.config.cluster.enabled is False
        assert a.state.store.replaced_edit is None
        # a restore that leaves no admin who can sign in (only an LDAP admin, LDAP off)
        backup = a.state.config.to_dict()
        backup["users"] = [{"username": "dir-admin", "password_hash": "", "role": "admin",
                            "source": "ldap"}]
        _write_backup(a, "config-20260104T000000Z.json", json.dumps(backup))
        refused(ui.post("/settings/backups/restore", {"name": "config-20260104T000000Z.json",
                                                      "accounts": "on"}),
                "Restore rejected: no admin could sign in afterwards")
        assert a.state.config.get_user("admin") is not None
        # delete / remove-account when the folder can't be changed
        with mock.patch.object(a.state.store, "delete_backup", side_effect=PermissionError(
                13, "Permission denied")):
            refused(ui.post("/settings/backups/delete", {"name": "config-20260101T000000Z.json"}),
                    "Could not delete:")
        with mock.patch.object(a.state.store, "remove_account", side_effect=PermissionError(
                13, "Permission denied")):
            refused(ui.post("/settings/backups/remove-account", {"username": "gone-user"}),
                    "Could not change the backups:")
        # config.json that does not load: the configuration in use stays
        with open(a.state.store.path, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        refused(ui.post("/settings/config/reload"),
                "config.json was not reloaded, the configuration in use stays:")
        assert a.state.config.get_user("admin") is not None
    print("backups: unreadable ones (preview, restore, mappings), the cluster left off, the "
          "address for the next start, no admin afterwards, delete / remove failing, a "
          "reload refused  OK")


def test_restore_preview_helpers() -> None:
    cur = AppConfig.from_dict({"users": users(
        {"username": "tfa", "password_hash": HASH, "role": "viewer", "totp_secret": "A" * 32})})
    other = AppConfig.from_dict({"users": [
        {"username": "admin", "password_hash": HASH, "role": "operator"},
        {"username": "boss", "password_hash": HASH, "role": "admin"},
        {"username": "tfa", "password_hash": HASH, "role": "viewer"}],
        "scoped_api_tokens": [{"id": "0123456789abcdef", "name": "coll", "sha256": "cd" * 32,
                               "scopes": ["fleet-monitor"]}]})
    me = cur.get_user("admin")
    changes = settings_routes._account_changes(cur, other)
    assert "Accounts it removes: op" in changes, changes
    assert "Accounts whose two-factor sign-in changes: tfa" in changes, changes
    assert any(c.startswith("The tokens for other nodes’ Fleet updates pages as they were "
                            "then: coll") for c in changes), changes
    pre = settings_routes._restore_preview("config-20260105T000000Z.json", cur, other, me)
    assert pre["notes"] == ["In this backup your account “admin” has the role operator."], pre
    no_me = AppConfig.from_dict({"users": [{"username": "boss", "password_hash": HASH,
                                            "role": "admin"}]})
    pre = settings_routes._restore_preview("config-20260105T000000Z.json", cur, no_me, me)
    assert pre["notes"] == ["Your account “admin” is not in this backup: restoring its "
                            "accounts signs you out."], pre
    pre = settings_routes._restore_preview("config-20260105T000000Z.json", cur,
                                           AppConfig.from_dict({}), me)
    assert pre["accounts_ok"] is False and pre["notes"] == [
        "This backup has no admin account, so its accounts can't be restored."], pre
    a = HistorySettings.from_dict({"default_mb": 64, "lines": {"m-aaa": {"off": True}}})
    b = HistorySettings.from_dict({"default_mb": 64, "lines": {"m-aaa": {"mb": 8}}})
    assert settings_routes._history_changes(a, b) == "m-aaa off → 8 MB"
    assert settings_routes._history_changes(b, a) == "m-aaa 8 MB → off"
    # a downloaded backup leaves out the session key; text that is no JSON object stays
    assert settings_routes._without_session_key("{nope") == "{nope"
    assert settings_routes._without_session_key("[1]") == "[1]"
    assert settings_routes._without_session_key('{"a": 1}') == '{"a": 1}'
    assert json.loads(settings_routes._without_session_key('{"secret_key": "s", "a": 1}')) \
        == {"a": 1}
    assert settings_routes._unreadable(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")) \
        == "it is not UTF-8 text"
    assert settings_routes._unreadable(ConfigError("no such backup")) == "no such backup"
    print("restore preview: accounts removed, two-factor changed, scoped tokens, your role or "
          "account in the backup, none without an admin; history changes; a download without "
          "the session key; why a backup can't be read  OK")


def test_settings_texts() -> None:
    one = [u for u in users() if u["username"] == "admin"]
    with App({"users": one, "mappings": [
            {"id": "a00000000001", "name": "one", "enabled": False,
             "serial": {"port": "/dev/ser2net-none"}, "network": {"port": 4001}}]}) as a:
        start(a)
        ui = Ui(a)
        for name in ("n1", "n2"):   # (a save keeps the configuration before it as a backup)
            done(ui.post("/settings/node-name", {"node_name": name}), "admin-interface")
        page = ui.get("/settings")[2]
        backups = page.split('id="backups"', 1)[1].split("</section>", 1)[0]
        assert "1 mapping, 1 user<" in backups and "1 mappings" not in backups, backups[:1500]
        token = page.split('id="api-token"', 1)[1].split("</section>", 1)[0]
        assert "admin unless you pick another" in token and "These tokens belong" not in token
    print("Settings: counts of one in the backups' list, the first API token's role  OK")


def main() -> None:
    t0 = time.monotonic()
    test_admin_tls_files_that_do_not_load()
    test_tls_upload_failures()
    test_import_paths()
    test_backup_paths()
    test_restore_preview_helpers()
    test_settings_texts()
    print(f"\nPASS: Settings: admin TLS, import, backups ({time.monotonic() - t0:.1f}s)")


if __name__ == "__main__":
    main()
