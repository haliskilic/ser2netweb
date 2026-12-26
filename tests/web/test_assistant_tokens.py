"""Assistant tokens (ser2netweb/aitokens.py): API tokens limited to lines and rights.

  * config: no new key while there are none; an entry is read to at most what it says (an
    unknown right or line is dropped, an unreadable end has passed, reading is never "ask"),
    with a note; the round trip is stable; a deleted account's go with it; a backup's account
    leaves with its own;
  * a line deleted for good leaves the tokens (`gone`) and doesn't come back to them with a line
    of the same id; one only deleted live keeps its place;
  * route_right: of all the routes the app registers an assistant token reaches the ones listed here
    and no other (a new route is out of reach until somebody says otherwise);
  * the gate over HTTP: its own lines, its rights, HEAD as GET, and one answer for everything
    else: another line, an unknown one, a deleted one, a list, an encoded slash, a trailing one,
    another letter case, the cluster's and the pages' addresses, a WebSocket; under a public URL's
    path the same;
  * no answer it gets names another line, or shows a secret;
  * whether it works at all: expired, switched off, paused, all paused, its account gone, below
    operator, unable to sign in, or (LDAP / OIDC) not signed in for N days, with nothing written
    to config.json at a sign-in; the same days for ordinary access tokens, off by default.

Run: python3 tests/web/test_assistant_tokens.py
"""
import dataclasses
import json
import re
import time
from unittest import mock

import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._server import free_port

from ser2netweb import aitokens, storage
from ser2netweb.config import ApiToken, AppConfig, ConfigError, _drop_backup_account
from ser2netweb.aitokens import AssistantToken, Reach, route_right
from ser2netweb.web.auth import hash_token
from ser2netweb.web.routes import assistant_tokens

MINE, OTHER, BUS, BUS2 = "aa11", "bb22", "cc33", "dd44"
FULL = {r: "free" for r in aitokens.RIGHTS}
SECRET_NAMES = ("Neighbour", "Foreign bus", "/dev/ser2net-other", OTHER, BUS2)


def raw_token(n: int) -> str:
    return f"s2n_assistant-token-number-{n}"


def entry(n: int, **extra) -> dict:
    return {"id": f"{n:016x}", "name": f"rig{n}", "sha256": hash_token(raw_token(n)),
            "created": time.time() - 100 * 86400, "expires": 0, "act_until": 0,
            "lines": [f"m-{MINE}", f"c-{BUS}"], "rights": dict(FULL), **extra}


def mapping(mid: str, name: str, port: str) -> dict:
    return {"id": mid, "name": name, "enabled": False, "kind": "net", "serial": {"port": port},
            "network": {"mode": "server", "bind_ip": "127.0.0.1", "port": free_port()},
            "mqtt": {"enabled": False, "password": "broker-pw"}}


def bus(bid: str, name: str) -> dict:
    return {"id": bid, "name": name, "enabled": False,
            "adapter": {"backend": "sim", "channel": name.replace(" ", "")}}


def config(tokens, **extra) -> dict:
    return {"users": [{"username": "admin", "password_hash": "x", "role": "admin"},
                      {"username": "op", "password_hash": "x", "role": "operator"},
                      {"username": "eve", "role": "operator", "source": "oidc"}],
            "oidc": {"enabled": True, "issuer": "https://id.example.net", "client_id": "s2n",
                     "client_secret": "x"},
            "mappings": [mapping(MINE, "Board", "/dev/ser2net-mine"),
                         mapping(OTHER, "Neighbour", "/dev/ser2net-other")],
            "can_buses": [bus(BUS, "Bench"), bus(BUS2, "Foreign bus")],
            "admin_ui": {"mcp": True}, "assistant_tokens": tokens, **extra}


def forget(state) -> None:
    """Nobody has a sign-in on record, for as far back as they go."""
    state.signins._last.clear()
    state.signins._since.clear()


def bearer(n: int, **more) -> dict:
    return {"Authorization": f"Bearer {raw_token(n)}", **more}


# ---------------------------------------------------------------- config.json
def test_config():
    plain = AppConfig.from_dict({}).to_dict()
    assert not [k for k in plain if "device" in k or "idle" in k], plain.keys()
    cfg = AppConfig.from_dict({"assistant_tokens": [entry(1)], "assistant_token_idle_days": 7,
                               "assistant_tokens_enabled": False, "personal_token_idle_days": 90})
    assert not cfg.load_notes, cfg.load_notes
    out = json.loads(json.dumps(cfg.to_dict()))
    assert out["assistant_tokens"] == [entry(1, created=cfg.assistant_tokens[0].created)], out
    assert (out["assistant_tokens_enabled"], out["assistant_token_idle_days"],
            out["personal_token_idle_days"]) == (False, 7, 90)
    assert AppConfig.from_dict(out).assistant_tokens == cfg.assistant_tokens
    t = cfg.assistant_tokens[0]
    assert t.role == "viewer" and t.audit_label == "assistant-token:rig1", t

    odd = [entry(1, rights={"read": "ask", "send": "yes", "run": "ask", "admin": "free",
                            "control": True}, lines=["m-a", "m-a", "x-1", "m-../etc", 5],
                 expires="soon", act_until="later", paused="no", role="admin"),
           entry(2, name="rig1"), entry(3, sha256="zz"), entry(4, lines="*"), "text",
           entry(5, lines=["m-a", "*"], rights=None), entry(1, name="same-id"),
           entry(6, user="gone"), entry(7, expires=True, act_until=float("nan")),
           entry(8, rights={"send": "free", "run": "ask"}),
           entry(9, rights={"read": "no", "control": "free"})]
    cfg = AppConfig.from_dict({"assistant_tokens": odd})
    cfg.validate()
    got = {t.name: t for t in cfg.assistant_tokens}
    assert list(got) == ["rig1", "rig5", "same-id", "rig7", "rig8", "rig9"], list(got)
    # (whatever a token does needs the right to read: without it, it has none)
    assert got["rig8"].rights == {} == got["rig9"].rights, got["rig8"]
    a = got["rig1"]
    assert a.rights == {"read": "free", "run": "ask"} and a.lines == ("m-a",), a
    assert a.expired() and a.act_ended() and a.paused is True and a.role == "viewer", a
    assert got["rig5"].lines == ("*",) and got["rig5"].rights == {}, got["rig5"]
    assert got["same-id"].id != a.id
    assert got["rig7"].expired() and got["rig7"].act_ended(), got["rig7"]
    notes = "\n".join(cfg.load_notes)
    for part in ('"soon"', "entry #2", "entry #3", "entry #4", "entry #5",
                 "its rights are now read, run (asks)", "accounts that no longer exist",
                 "('rig8') had rights to do something without \"read\"",
                 "('rig9') had rights to do something without \"read\""):
        assert part in notes, (part, notes)
    for raw, days in ((-4, 30), ("x", 30), (True, 30), (1e9, 3650), (0, 0), (None, 30),
                      (0.5, 1), (29.2, 30), (float("nan"), 30)):   # (never "never" by rounding)
        assert AppConfig.from_dict({"assistant_token_idle_days": raw}).assistant_token_idle_days \
            == days, raw
    assert AppConfig.from_dict({"assistant_tokens_enabled": "yes"}).assistant_tokens_enabled is False
    doc = {"users": [{"username": "op"}, {"username": "x"}],
           "assistant_tokens": [{"user": "op"}, {"user": ""}]}
    assert _drop_backup_account(doc, "op") and doc["assistant_tokens"] == [{"user": ""}], doc
    print("config: no key without them; read to at most what is said; stable round trip  OK")


def test_may():
    t = AssistantToken(id="1", name="a", lines=("m-a",), rights={"read": "ask", "send": "ask",
                                                              "run": "free", "fly": "free"})
    assert [t.may("m-a", r) for r in ("read", "send", "run", "control", "fly")] \
        == ["free", "ask", "free", "", ""]
    less = dataclasses.replace(t, rights={"send": "free", "run": "ask"})
    assert not [r for r in aitokens.RIGHTS if less.may("m-a", r)], "acts without reading"
    assert t.may("m-b", "read") == "" and not t.acts_on("m-b") and t.acts_on("m-a")
    everywhere = dataclasses.replace(t, lines=("*",), rights={"read": "free"})
    assert everywhere.may("c-x", "read") == "free" and not everywhere.acts_on("c-x")
    # one that names a thousand lines is asked for each of them, at every /info
    class Lines(tuple):
        def __contains__(self, key):
            raise AssertionError("its lines are looked through one by one")
    wide = dataclasses.replace(t, lines=Lines(f"m-{n:012x}" for n in range(1000)))
    assert sum(wide.may(key, r) == "free" for key in wide.lines for r in ("read", "run")) == 2000
    assert not wide.has_line("m-a") and wide == dataclasses.replace(wide), "not a field of it"
    wide.lines = ("m-a",)
    assert wide.has_line("m-a") and not wide.has_line("m-000000000001")
    print("may: a line and a right it was given, nothing else; reading never asks  OK")


# ---------------------------------------------------------------- the routes
OPEN = {
    ("POST", "/mcp"): Reach("", "read"),
    ("GET", "/api/v1/info"): Reach("", "read"),
    ("GET", "/api/v1/mappings/{mid}"): Reach("m-x1", "read"),
    ("GET", "/api/v1/mappings/{mid}/lines"): Reach("m-x1", "read"),
    ("GET", "/api/v1/can/buses/{bid}"): Reach("c-x1", "read"),
    ("GET", "/api/v1/can/buses/{bid}/status"): Reach("c-x1", "read"),
    ("GET", "/api/v1/can/buses/{bid}/ids"): Reach("c-x1", "read"),
    ("GET", "/api/v1/can/buses/{bid}/frames"): Reach("c-x1", "read"),
    ("GET", "/api/v1/can/buses/{bid}/diagnosis"): Reach("c-x1", "read"),
    ("GET", "/api/v1/can/buses/{bid}/signals"): Reach("c-x1", "read"),
    ("GET", "/api/v1/can/buses/{bid}/signals/messages"): Reach("c-x1", "read"),
    ("GET", "/api/v1/history/{key}"): Reach("m-x1", "read"),
    ("GET", "/api/v1/history/{key}/sessions"): Reach("m-x1", "read"),
    ("GET", "/api/v1/history/{key}/events"): Reach("m-x1", "read"),
    ("GET", "/api/v1/history/{key}/export"): Reach("m-x1", "read"),
    ("GET", "/api/v1/history/{key}/verify"): Reach("m-x1", "read"),
    ("GET", "/api/v1/history/{key}/marks"): Reach("m-x1", "read"),
    ("POST", "/api/v1/mappings/{mid}/exchange"): Reach("m-x1", "send"),
    ("POST", "/api/v1/can/buses/{bid}/send"): Reach("c-x1", "send"),
    ("GET", "/api/v1/can/buses/{bid}/send/{batch}"): Reach("c-x1", "send"),
    ("DELETE", "/api/v1/can/buses/{bid}/send/{batch}"): Reach("c-x1", "send"),
    ("POST", "/api/v1/mappings/{mid}/lines"): Reach("m-x1", "control"),
    ("POST", "/api/v1/mappings/{mid}/break"): Reach("m-x1", "control"),
    ("POST", "/api/v1/console/run"): Reach("", "run"),
    ("GET", "/api/v1/console/jobs/{jid}"): Reach("", "run"),
    ("GET", "/api/v1/console/jobs/{jid}/transcript"): Reach("", "run"),
    ("POST", "/api/v1/console/jobs/{jid}/stop"): Reach("", "run"),
    ("POST", "/api/v1/can/buses/{bid}/restart"): Reach("c-x1", "restart"),
    ("POST", "/api/v1/assistants/reservations/{line}"): Reach("m-x1", "act"),
    ("DELETE", "/api/v1/assistants/reservations/{line}"): Reach("m-x1", "act"),
}


def test_routes(app):
    from tests.web.test_route_access import registered_routes
    filled = {"key": "m-x1", "line": "m-x1", "name:path": "a/b"}
    seen = set()
    for method, path in registered_routes(app.app):
        real = re.sub(r"\{([^}]+)\}", lambda m: filled.get(m.group(1), "x1"), path)
        got = route_right(method, real)
        want = OPEN.get((method, path))
        if (method, path) == ("POST", "/api/v1/mappings/{mid}/{action}"):
            assert got is None and route_right(method, "/api/v1/mappings/x1/restart") \
                == Reach("m-x1", "restart")
            continue
        assert got == want, (method, path, got)
        seen.add((method, path))
    missing = {k for k in OPEN if k not in seen and "/assistants/" not in k[1]}
    assert not missing, missing   # (the /assistants routes: the desk's)
    for method, path in (
            ("GET", "/api/v1/mappings"), ("GET", "/api/v1/mappings/"), ("GET", "/api/v1/status"),
            ("GET", "/api/v1/mappings/x1/"), ("GET", "/api/v1/mappings/x1/lines/"),
            ("GET", "/api/v1/mappings/x1\n"), ("GET", "/api/v1/mappings/x1/../bb"),
            ("GET", "/api/v1/mappings//x1"), ("GET", "/API/v1/mappings/x1"),
            ("GET", "/api/v1/mappings/x%31"), ("GET", "/x/api/v1/mappings/x1"),
            ("GET", "/api/v1/history"), ("GET", "/api/v1/history/overview"),
            ("GET", "/api/v1/history/nodes/n/m-x1"), ("GET", "/api/v1/history/archive"),
            ("GET", "/api/v1/history/z-x1"), ("GET", "/api/v1/history/m-x1/settings"),
            ("GET", "/api/v1/can/buses"), ("GET", "/api/v1/can/buses/x1/pcap"),
            ("POST", "/api/v1/mappings/x1/start"), ("POST", "/api/v1/mappings/x1/stop"),
            ("POST", "/api/v1/mappings/x1/revert"), ("PUT", "/api/v1/mappings/x1"),
            ("DELETE", "/api/v1/mappings/x1"), ("WS", "/api/v1/can/buses/x1/stream"),
            ("GET", "/mcp"), ("POST", "/mcp/"), ("post", "/mcp"), ("", "/mcp"),
            ("GET", "/api/v1/assistants"), ("POST", "/api/v1/assistants/pause"),
            ("GET", "/api/v1/assistants/reservations/m-x1"),
            ("GET", "/api/mappings/x1/lines"), ("GET", "/api/cluster/local")):
        assert route_right(method, path) is None, (method, path)
    assert route_right("HEAD", "/api/v1/mappings/x1") == Reach("m-x1", "read")
    print(f"routes: {len(OPEN) + 1} of the app's routes are in reach, no other  OK")


# ---------------------------------------------------------------- over HTTP
def test_gate(app):
    def get(path, n=1, method="GET", **kw):
        st, _h, body = app.call(method, path, headers=bearer(n, **kw))
        return st, body

    m, c, h = f"/api/v1/mappings/{MINE}", f"/api/v1/can/buses/{BUS}", f"/api/v1/history/m-{MINE}"
    for path in (m, m + "/lines", c, c + "/status", c + "/ids", c + "/frames", c + "/diagnosis",
                 c + "/signals", c + "/signals/messages", h, h + "/sessions", h + "/events",
                 h + "/export?format=csv", h + "/verify", h + "/marks", "/api/v1/info"):
        st, body = get(path)
        assert st == 200, (path, st, body[:200])
        assert not [s for s in SECRET_NAMES if s in body], (path, body[:400])
        assert "broker-pw" not in body, path
        assert get(path, method="HEAD")[0] == 200, path
    info = json.loads(get("/api/v1/info")[1])["caller"]
    assert info["role"] == "viewer" and info["scopes"] == [], info
    assert [(x["line"], x["name"]) for x in info["assistant_token"]["lines"]] \
        == [(f"m-{MINE}", "Board"), (f"c-{BUS}", "Bench")], info
    assert info["assistant_token"]["lines"][0]["may"] == FULL, info

    # everything else has one answer, whatever there is
    refused = get(f"/api/v1/mappings/{OTHER}")
    assert refused[0] == 403 and json.loads(refused[1])["error"] == "forbidden", refused
    assert not [s for s in SECRET_NAMES if s in refused[1]], refused
    for path in ("/api/v1/mappings/nosuch", "/api/v1/mappings", "/api/v1/status",
                 "/api/v1/metrics", "/api/v1/history", f"/api/v1/history/m-{OTHER}/events",
                 "/api/v1/history/m-nosuch/events", f"/api/v1/can/buses/{BUS2}/frames",
                 "/api/v1/can/buses", m + "/", m + "/lines/", f"/api/v1/mappings/{MINE.upper()}",
                 f"/api/v1/mappings/{MINE}/../{OTHER}", f"/api/v1/mappings//{MINE}",
                 f"/api/v1/history/nodes/x/m-{MINE}", "/api/v1/history/overview",
                 "/api/v1/console/library", "/api/v1/console/jobs", "/api/v1/config/versions",
                 "/api/v1/nosuch", "/api/v1", "/api/v1/", m + "/traces", m + "/bootenv",
                 c + "/pcap", c + "/recordings", "/api/v1/ports", "/api/v1/updates"):
        assert get(path) == refused, (path, get(path)[0])
        assert get(path, method="HEAD")[0] == 403, path
    for method, path in (("PUT", m), ("PATCH", m), ("DELETE", m), ("POST", m + "/start"),
                         ("POST", m + "/stop"), ("POST", m + "/save-default"),
                         ("POST", m + "/capture"), ("POST", "/api/v1/mappings"),
                         ("POST", "/api/v1/import"), ("POST", "/api/v1/config/restore"),
                         ("POST", "/api/v1/console/library"), ("POST", c + "/lock"),
                         ("POST", c + "/periodic"), ("POST", c + "/jobs"), ("PUT", c + "/settings"),
                         ("OPTIONS", m), ("POST", f"/api/v1/mappings/{OTHER}/exchange"),
                         ("POST", f"/api/v1/can/buses/{BUS2}/send")):
        assert get(path, method=method) == refused, (method, path, get(path, method=method))
    # the pages, the cluster's calls: no session, so no way in with a token
    for path in ("/", "/settings", "/api/status", f"/api/mappings/{MINE}/lines", "/metrics",
                 "/api/cluster/local", f"/api/cluster/mapping-data?id={MINE}"):
        st, body = get(path)
        assert st in (303, 401, 403, 404), (path, st)
        assert "Board" not in body and "Neighbour" not in body, path
    for path in (f"/api/v1/can/buses/{BUS}/stream", f"/api/mappings/{MINE}/console",
                 f"/api/mappings/{MINE}/traffic"):
        msg = app.websocket(path, headers=bearer(1))
        assert msg["type"] != "websocket.accept", (path, msg)

    # a right it doesn't have; another token's reading only
    st, body = get(m + "/exchange", 2, "POST")
    assert st == 403 and "'send' on this line" in body, (st, body)
    assert get(f"/api/v1/mappings/{OTHER}/exchange", 2, "POST")[1] == refused[1]
    st, body = get("/api/v1/console/run", 2, "POST")
    assert st == 403 and "'run'" in body, (st, body)
    st, body = get(f"/api/v1/assistants/reservations/m-{MINE}", 2, "POST")
    assert st == 403 and "only reads on this line" in body, (st, body)
    # its time to act is over: it still reads
    st, body = get(m + "/exchange", 3, "POST")
    assert st == 403 and json.loads(body)["error"] == "act_ended", (st, body)
    assert get(m, 3)[0] == 200
    # "every line": those there are, and those to come
    assert get(f"/api/v1/mappings/{OTHER}", 4)[0] == 200
    assert get("/api/v1/mappings/nosuch", 4) == refused == get("/api/v1/mappings", 4)
    # MCP: in reach (and nothing there for it but what the tools give)
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    st, _h, body = app.call("POST", "/mcp", json_body=call, headers=bearer(1))
    assert st == 200 and "Neighbour" not in body, (st, body[:300])
    print("gate: its lines and rights; one and the same answer for all else, no other name  OK")


def test_paused_mcp(app):
    """A paused token gets as far as POST /mcp, without a line; nowhere else."""
    from ser2netweb import aitokens
    from ser2netweb.web import auth
    state, seen = app.state, []
    check = auth.check_api_token

    def looking(*args, **kw):
        seen.append(check(*args, **kw))
        return seen[-1]
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    before, auth.check_api_token = list(state.config.assistant_tokens), looking
    try:
        for why in ("it", "all"):
            if why == "it":
                state.config.assistant_tokens = [aitokens.with_pause(t, aitokens.OWNER, True)
                                              for t in before]
            else:
                state.config.assistant_tokens, state.config.assistants_paused = list(before), True
            for n in (1, 4):   # (4: every line)
                for path in ("/mcp", "/mcp/"):   # (the server takes both for the same)
                    st, _h, body = app.call("POST", path, json_body=call, headers=bearer(n))
                    refusal, token = seen[-1]
                    assert st == 200 and refusal is None, (why, n, st, body[:200])
                    assert token.paused and token.lines == () and not aitokens.lines_of(
                        state.config, token), (why, n, token)
                assert aitokens.live(state, token.id) is None
                for method, path in (("GET", "/api/v1/info"), ("GET", f"/api/v1/mappings/{MINE}"),
                                     ("GET", "/mcp"),
                                     ("POST", f"/api/v1/mappings/{MINE}/exchange")):
                    st, _h, body = app.call(method, path, headers=bearer(n),
                                            json_body=call if method == "POST" else None)
                    assert st in (403, 405) and "Board" not in body, (why, method, path, st)
            want = "this assistant token" if why == "it" else "all assistant tokens"
            assert want in app.call("GET", "/api/v1/info", headers=bearer(1))[2]
        # one that is refused for another reason stays refused
        state.config.assistant_tokens = [aitokens.replaced(t, expires=1.0) for t in before]
        assert app.call("POST", "/mcp", json_body=call, headers=bearer(1))[0] == 401
    finally:
        auth.check_api_token = check
        state.config.assistant_tokens, state.config.assistants_paused = before, False
    print("a paused token: MCP may tell it so, with no line; everything else 403  OK")


def test_base_path(app):
    app.state.config.admin_ui.public_url = "https://gw.example.net/serial"
    app.state.config.admin_ui.trusted_proxies = ["127.0.0.1"]
    try:
        head = bearer(1, **{"X-Forwarded-Prefix": "/serial"})
        for path, want in ((f"/serial/api/v1/mappings/{MINE}", 200),
                           (f"/serial/api/v1/mappings/{OTHER}", 403),
                           ("/serial/api/v1/mappings", 403),
                           (f"/serial/serial/api/v1/mappings/{MINE}", (303, 401, 404))):
            st, _h, body = app.call("GET", path, headers=head)
            assert st == want or isinstance(want, tuple) and st in want, (path, st, body[:200])
    finally:
        app.state.config.admin_ui.public_url = ""
        app.state.config.admin_ui.trusted_proxies = []
    print("under a public URL's path: the same  OK")


# ---------------------------------------------------------------- does it work now
def test_works(app):
    state, m = app.state, f"/api/v1/mappings/{MINE}"
    cfg = state.config

    def ask(n):
        st, h, body = app.call("GET", m, headers=bearer(n))
        return st, json.loads(body).get("detail", "") if st != 200 else ""

    state.signins.loaded = True
    assert ask(1) == (200, "") == ask(6)
    assert ask(5) == (401, "API token expired")
    assert ask(7) == (403, "a person paused this assistant token")
    assert state.api_token_used.get(f"{1:016x}") and f"{5:016x}" not in state.api_token_used
    cfg.assistant_tokens_enabled = False
    assert ask(1)[0] == 401 and "switched off" in ask(1)[1]
    cfg.assistant_tokens_enabled, cfg.personal_tokens_enabled = True, False   # (their own switch)
    assert ask(1)[0] == ask(6)[0] == 200
    cfg.personal_tokens_enabled = True

    op = cfg.get_user("op")
    op.role = "viewer"
    assert ask(6) == (401, "the token's account is no longer an operator")
    assert aitokens.live(state, f"{6:016x}") is None
    op.role = "admin"
    assert ask(6)[0] == 200 and json.loads(app.call("GET", "/api/v1/info", headers=bearer(6))[2]
                                           )["caller"]["role"] == "viewer"
    op.role = "operator"
    cfg.users.remove(op)
    assert ask(6)[0] == 401 and "no longer exists" in ask(6)[1]
    cfg.users.append(op)

    # an OIDC account's rest once it has not signed in for so many days
    assert ask(8)[0] == 401 and "not signed in for 30 days" in ask(8)[1], ask(8)
    before = json.dumps(cfg.to_dict())
    state.signins.note("eve", "oidc", time.time() - 29 * 86400)
    assert ask(8) == (200, "")
    assert json.dumps(cfg.to_dict()) == before
    cfg.assistant_token_idle_days = 10
    assert ask(8)[0] == 401
    state.signins.note("eve", "oidc")
    assert ask(8)[0] == 200
    forget(state)
    cfg.assistant_token_idle_days = 0
    assert ask(8)[0] == 200
    cfg.assistant_token_idle_days = 30
    state.signins.loaded = False
    assert ask(8)[0] == 503, ask(8)    # (the audit log isn't read yet)
    state.signins.loaded = True
    eve = cfg.get_user("eve")
    eve.no_role = True
    assert ask(8)[0] == 401 and "can't sign in" in ask(8)[1]
    eve.no_role = False
    # ordinary access tokens: only when an admin sets the days
    assert ask(9)[0] == 200
    cfg.personal_token_idle_days = 20
    assert ask(9)[0] == 401 and "not signed in for 20 days" in ask(9)[1], ask(9)
    state.signins.note("eve", "oidc")
    assert ask(9)[0] == 200
    cfg.personal_token_idle_days = 0
    print("works: its switch, pause, end, account and the days without a sign-in  OK")


def test_made_with(app):
    """One made with an access token (9: eve's) goes with it, and rests with it."""
    state, cfg = app.state, app.state.config
    before = list(cfg.assistant_tokens)
    maker = next(t for t in cfg.personal_tokens if t.id == f"{9:016x}")

    def ask(n):
        st, _h, body = app.call("GET", f"/api/v1/mappings/{MINE}", headers=bearer(n))
        return st, json.loads(body).get("detail", "") if st != 200 else ""

    # config.json: its maker's id is kept; one whose maker isn't there goes, with a note
    raw = config([entry(20, made_by=f"{9:016x}"), entry(21, made_by=f"{7:016x}"),
                  entry(22, made_by=["?"]), entry(23)],
                 personal_tokens=cfg.to_dict()["personal_tokens"])
    loaded = AppConfig.from_dict(raw)
    assert [t.name for t in loaded.assistant_tokens] == ["rig20", "rig23"], loaded.assistant_tokens
    assert any("rig21" in n and "rig22" in n for n in loaded.load_notes), loaded.load_notes
    assert loaded.to_dict()["assistant_tokens"][0]["made_by"] == f"{9:016x}"
    assert "made_by" not in loaded.to_dict()["assistant_tokens"][1]

    cfg.assistant_tokens = [*before, *loaded.assistant_tokens]
    try:
        assert ask(20) == (200, "") == ask(23)
        cfg.personal_tokens_enabled = False
        assert ask(20)[0] == 401 and "switched off" in ask(20)[1] and ask(23)[0] == 200
        cfg.personal_tokens_enabled, cfg.personal_token_idle_days = True, 20
        forget(state)
        assert ask(20)[0] == 401 and "rests" in ask(20)[1] and ask(23)[0] == 200, ask(20)
        cfg.personal_token_idle_days, eve = 0, cfg.get_user("eve")
        eve.role = "viewer"
        assert ask(20)[0] == 401 and "no longer an operator" in ask(20)[1], ask(20)
        eve.role = "operator"
        # over: refused at once, gone with the hourly look (or any change), and why
        maker.expires = time.time() - 1
        assert ask(20)[0] == 401 and "expired" in ask(20)[1], ask(20)
        app.loop.run_until_complete(state.revoke_outlived_tokens())
        left = [t.name for t in cfg.assistant_tokens]
        assert "rig20" not in left and "rig23" in left, left
        with open(state.audit_path, encoding="utf-8") as f:
            said = [x for x in f if "assistant_token_revoke" in x]
        assert len(said) == 1 and "rig20: " in said[0] \
            and "eve (token:rig9), which has expired" in said[0], said
    finally:
        maker.expires, cfg.assistant_tokens = 0.0, before
        cfg.personal_tokens_enabled, cfg.personal_token_idle_days = True, 0
    print("made with an access token: ends, rests and goes with it  OK")


def test_made_with_api_token(app):
    """One made with a named API token, or the main one, goes with that one too."""
    state, cfg = app.state, app.state.config
    before = list(cfg.assistant_tokens)
    main, named = raw_token(40), raw_token(41)
    new = {"lines": "*", "rights": {"read": "free"}, "account": False}

    def make(raw, name, **more):
        st, _h, body = app.call("POST", "/api/v1/assistant-tokens", json_body={
            **new, "name": name, **more}, headers={"Authorization": f"Bearer {raw}"})
        return st, json.loads(body)

    def works(made):
        st, _h, body = app.call("GET", "/api/v1/info", headers={
            "Authorization": "Bearer " + made["token"]})
        return st, json.loads(body).get("detail", "") if st != 200 else ""

    async def edit(change):
        async with state.edit_config():
            change()

    def run(change):
        n = len(said())
        app.loop.run_until_complete(edit(change))
        return said()[n:]

    def said():
        with open(state.audit_path, encoding="utf-8") as f:
            return [x for x in f if "assistant_token_revoke" in x]

    def main_is(raw, role="admin"):
        cfg.api_token_hash, cfg.api_token_role = hash_token(raw) if raw else "", role
    try:
        run(lambda: main_is(main))
        run(lambda: cfg.api_tokens.append(ApiToken(
            id="ab" * 8, name="lab", sha256=hash_token(named), role="admin", created=1.0,
            expires=time.time() + 5 * 86400)))
        (st, a), (_s, b), (_s, c) = make(main, "a"), make(named, "b", expires_days=0), \
            make(named, "c")
        assert st == 201 and (a["made_with"], b["made_with"]) == ("api-token", "lab"), (a, b)
        assert b["expires"] == cfg.api_tokens[-1].expires, "no longer than its maker"
        assert [works(t)[0] for t in (a, b, c)] == [200, 200, 200]
        raw = cfg.to_dict()
        assert cfg.api_token_hash[:12] not in json.dumps(raw["assistant_tokens"])
        # config.json as it is: they stay; without the tokens they were made with: gone, a note
        assert len(AppConfig.from_dict(raw).assistant_tokens) == len(before) + 3
        for less in ({"api_token_hash": hash_token("another")}, {"api_tokens": []}):
            loaded = AppConfig.from_dict({**raw, **less})
            left = {t.name for t in loaded.assistant_tokens} & {"a", "b", "c"}
            assert left == ({"b", "c"} if "api_token_hash" in less else {"a"}), left
            assert any("made with a REST token that no longer exists" in n
                       for n in loaded.load_notes), loaded.load_notes
        # the main token's role: with less than an operator's they rest, and are back with it
        assert run(lambda: main_is(main, "viewer")) == []
        assert works(a) == (401, "the API token it was made with only reads now")
        assert run(lambda: main_is(main)) == [] and works(a)[0] == 200
        # it is replaced: what it made goes, and why
        lines = run(lambda: main_is(raw_token(42)))
        assert len(lines) == 1 and "made with the API token api-token, which was replaced or " \
            "revoked" in lines[0] and "a: " in lines[0] and "(with its API token)" in lines[0], lines
        assert works(a)[0] == 401 and works(b)[0] == 200
        st, a = make(raw_token(42), "a")
        assert st == 201 and len(run(lambda: main_is(""))) == 1 and works(a)[0] == 401
        # the named one expires (b, c end with it at the latest), or is revoked
        cfg.api_tokens[-1].expires = time.time() - 1
        assert works(b)[0] == works(c)[0] == 401 and "expired" in works(c)[1], works(c)
        cfg.api_tokens[-1].expires = 0.0
        assert works(c)[0] == 200
        lines = run(lambda: cfg.api_tokens.pop())
        assert len(lines) == 2 and all(
            "made with the API token api-token:lab, which was revoked" in x for x in lines), lines
        assert [t.name for t in cfg.assistant_tokens] == [t.name for t in before]
        # it was there when the call was checked, not any more when the token is made
        gone = assistant_tokens.Manager("", "", "admin", "api-token:lab", "1", 0.0, "ab" * 8)
        try:
            app.loop.run_until_complete(assistant_tokens.make(
                state, gone, name="late", lines="*", rights={"read": "free"}, for_account=False))
            raise AssertionError("made with a token that is gone")
        except ConfigError as e:
            assert "revoked meanwhile" in str(e), e
    finally:
        cfg.assistant_tokens, cfg.api_token_hash, cfg.api_tokens = before, "", []
        cfg.api_token_role = "admin"
    print("made with an API token: goes with it, replaced, revoked or expired  OK")


def test_resting_maker(app):
    """While its account rests, an access token (9: eve's) neither makes an assistant token nor
    changes one: it would go on that way without anybody signing in. Pausing goes on."""
    state, cfg = app.state, app.state.config
    before = list(cfg.assistant_tokens)
    maker = next(t for t in cfg.personal_tokens if t.id == f"{9:016x}")
    new = {"name": "fresh", "lines": "*", "rights": {"read": "free"}}

    def ask(method, path="", body=None):
        st, h, text = app.call(method, "/api/v1/assistant-tokens" + path, json_body=body,
                               headers=bearer(9))
        return st, json.loads(text), dict(h)
    forget(state)
    try:
        cfg.assistant_tokens = [*before, dataclasses.replace(
            before[0], id=f"{30:016x}", name="hers", user="eve", source="oidc", paused=False)]
        path = f"/{30:016x}"
        for method, where, body in (("POST", "", new), ("PATCH", path, {"expires_days": 0}),
                                    ("PATCH", path, {"paused": True, "act_hours": 5})):
            st, got, _h = ask(method, where, body)
            assert (st, got["error"]) == (403, "resting") and "30 days" in got["detail"], got
        assert cfg.assistant_tokens[-1].name == "hers" and not cfg.assistant_tokens[-1].paused
        assert ask("PATCH", path, {"paused": True})[0] == 200
        assert ask("PATCH", path, {"paused": False})[0] == 200
        state.signins.loaded = False
        assert ask("POST", body=new)[:1] == (503,)
        state.signins.loaded = True
        state.signins.note("eve", "oidc", time.time() - 29 * 86400)
        assert ask("PATCH", path, {"act_hours": 5})[0] == 200
        st, made, _h = ask("POST", body=new)
        assert st == 201, made

        def works():
            return app.call("GET", "/api/v1/info", headers={
                "Authorization": "Bearer " + made["token"]})[0]
        # it was made just now, but that is no sign-in of eve's: the access token's making was
        assert works() == 200
        forget(state)
        assert works() == 401
        maker.created = time.time()
        assert works() == 200
        assert ask("DELETE", path)[0] == 200
    finally:
        maker.created, cfg.assistant_tokens = time.time() - 100 * 86400, before
        forget(state)
    print("an access token of a resting account makes and changes no assistant token  OK")


def test_starting(app):
    """Until the sign-ins are read, the access token of an account that may rest waits too."""
    state, cfg = app.state, app.state.config
    cfg.personal_token_idle_days, state.signins.loaded = 20, False
    try:
        st, h, body = app.call("GET", "/api/v1/info", headers=bearer(9))
        assert (st, json.loads(body)["error"]) == (503, "starting"), (st, body)
        assert dict(h)["retry-after"] == "2", h
        state.signins.loaded = True
        st, _h, body = app.call("GET", "/api/v1/info", headers=bearer(9))
        assert st == 401 and "not signed in for 20 days" in body, (st, body)
    finally:
        cfg.personal_token_idle_days, state.signins.loaded = 0, True
    assert app.call("GET", "/api/v1/info", headers=bearer(9))[0] == 200
    print("just after the start an access token whose account may rest is told to wait  OK")


def test_clock(app):
    """The end times are made with the clock they are checked with (storage.now(), for what is
    removed by its age, goes on from the start's when the clock is set)."""
    cfg = app.state.config
    before = list(cfg.assistant_tokens)
    app.state.signins.note("eve", "oidc")
    try:
        with mock.patch.object(storage, "now", lambda: time.time() - 40 * 86400):
            st, _h, body = app.call("POST", "/api/v1/assistant-tokens", headers=bearer(9), json_body={
                "name": "clock", "lines": "*", "rights": {"read": "free"}, "expires_days": 1,
                "act_hours": 1})
            assert st == 201, body
            t = cfg.assistant_tokens[-1]
            assert abs(t.created - time.time()) < 60 and abs(t.expires - time.time() - 86400) < 60
            assert abs(t.act_until - time.time() - 3600) < 60 and not t.expired(), t
            eve = cfg.get_user("eve")
            forget(app.state)
            assert aitokens.owner_rests(app.state, eve, time.time() - 31 * 86400, 30) is True
    finally:
        cfg.assistant_tokens = before
    print("end times count from the clock they are compared with  OK")


def test_names_once(app):
    """However many lines and tokens: every name is looked up once per answer."""
    cfg = app.state.config
    with mock.patch.object(aitokens, "line_name", side_effect=AssertionError("one by one")), \
            mock.patch.object(aitokens, "line_names", wraps=aitokens.line_names) as names:
        assert app.call("GET", "/api/v1/assistant-tokens", headers=bearer(9))[0] == 200
        assert names.call_count == 1
        got = aitokens.view(cfg, next(t for t in cfg.assistant_tokens if t.lines == ("*",)))
        assert [e["name"] for e in got["lines"]] == ["Board", "Neighbour", "Bench", "Foreign bus"]
        assert names.call_count == 2
    print("names: one look-up per answer  OK")


# ---------------------------------------------------------------- a line that goes
def test_gone_line(app):
    state = app.state

    async def edit(change):
        async with state.edit_config():
            change(state.config)

    def run(change):
        app.loop.run_until_complete(edit(change))

    def token():
        return next(t for t in state.config.assistant_tokens if t.name == "rig1")

    board = state.config.get_mapping(MINE)
    run(lambda cfg: cfg.mappings.remove(board))
    assert token().lines == (f"m-{MINE}", f"c-{BUS}"), token()   # (deleted live only)
    assert app.call("GET", f"/api/v1/mappings/{MINE}", headers=bearer(1))[0] == 403
    assert app.call("GET", f"/api/v1/history/m-{MINE}/events", headers=bearer(1))[0] == 403
    assert app.call("GET", f"/api/v1/history/m-{MINE}/events", headers=bearer(4))[0] == 403
    run(lambda cfg: cfg.mappings.append(board))
    assert app.call("GET", f"/api/v1/mappings/{MINE}", headers=bearer(1))[0] == 200

    run(lambda cfg: (cfg.mappings.remove(board), state.saved.mappings[:0], state.saved.mappings
                     .remove(next(m for m in state.saved.mappings if m.id == MINE))))
    assert token().lines == (f"c-{BUS}",) and token().gone == (f"m-{MINE}",), token()
    run(lambda cfg: cfg.mappings.append(board))
    assert app.call("GET", f"/api/v1/mappings/{MINE}", headers=bearer(1))[0] == 403
    assert state.config.to_dict()["assistant_tokens"][0]["gone"] == [f"m-{MINE}"]
    try:   # (a refused change leaves the tokens as they were)
        run(lambda cfg: (cfg.can_buses.clear(), state.saved.can_buses.clear(),
                         (_ for _ in ()).throw(ConfigError("no"))))
    except ConfigError:
        pass
    assert token().lines == (f"c-{BUS}",), token()
    run(lambda cfg: cfg.users.remove(cfg.get_user("op")))
    assert not [t for t in state.config.assistant_tokens if t.user == "op"]
    print("a line deleted for good leaves the tokens and doesn't come back to them  OK")


def main():
    test_config()
    test_may()
    tokens = [entry(1), entry(2, rights={"read": "free"}), entry(3, act_until=5),
              entry(4, lines=["*"]), entry(5, expires=5), entry(6, user="op", source="local"),
              entry(7, paused=True), entry(8, user="eve", source="oidc")]
    mine = {**entry(9), "role": "operator", "user": "eve", "source": "oidc"}
    with App(config(tokens, personal_tokens=[{k: v for k, v in mine.items() if k not in (
            "lines", "rights", "act_until")}])) as app:
        assert len(app.state.config.assistant_tokens) == 8, app.state.config.load_notes
        app.state.saved = type(app.state.saved)(list(app.state.config.mappings),
                                                list(app.state.config.can_buses))
        test_routes(app)
        test_gate(app)
        test_paused_mcp(app)
        test_base_path(app)
        test_works(app)
        test_made_with(app)
        test_made_with_api_token(app)
        test_resting_maker(app)
        test_starting(app)
        test_clock(app)
        test_names_once(app)
        test_gone_line(app)
    print("PASS: assistant tokens, their checks and settings")


if __name__ == "__main__":
    main()
