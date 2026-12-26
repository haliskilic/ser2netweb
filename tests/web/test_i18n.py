"""The web UI's Turkish translation is complete and consistent.

  * the codes a console or bootloader job ends with have words in the pages' texts;
  * every string wrapped for translation — _("...") in the templates and in the Python
    sources, and both forms of an ngettext("...", "...", n) — has an entry in
    ser2netweb/locale/tr.json, and every entry is still used; the two forms of a text with a
    count have the same placeholders, and no text writes a count as "(s)";
  * the Turkish texts address the reader informally, use one name for a thing, name buttons,
    fields and documents as they are, and the diagnosis' sentences begin with a capital;
  * the languages are listed once (i18n.LANGUAGES; config.UI_LANGUAGES is derived from
    it), and every one but English has its catalog file;
  * a translation keeps the placeholders of its English source ({0} {1} in Python,
    %(name)s in templates) and the HTML tags in it, and can't break the formatting (a
    bare % in a template string, a stray brace in a Python one);
  * the language is chosen from the visitor's choice (cookie), the admin's default or
    the browser (Accept-Language), and English is the fallback;
  * a language whose catalog can't be loaded (left out of a build) is reported for the
    start-up warning instead of silently showing English;
  * pages really render in Turkish (and English), the language switch works, and the
    REST API, logs and audit log stay English.

Run: python3 tests/web/test_i18n.py
"""
import ast
import glob
import json
import os
import re
import tempfile

import markupsafe
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT, Browser, Server

from ser2netweb import i18n
from ser2netweb.web.auth import hash_password

TEMPLATES = os.path.join(ROOT, "ser2netweb", "web", "templates")
CATALOG = os.path.join(ROOT, "ser2netweb", "locale", "tr.json")
# _("...") / _('...') in templates (the first argument; Jinja string escapes are rare)
_TEMPLATE_CALL = re.compile(r"""\b_\(\s*(?P<q>["'])(?P<s>(?:\\.|(?!(?P=q)).)*)(?P=q)""", re.S)
# ngettext("one", "other", n) in templates: both forms; for app.js (base.html) the two
# forms are a list, [_("one"), _("other")]
_TEMPLATE_PLURAL = re.compile(r"""\bngettext\(\s*(?P<q>["'])(?P<s>(?:\\.|(?!(?P=q)).)*)(?P=q)\s*,"""
                              r"""\s*(?P<q2>["'])(?P<p>(?:\\.|(?!(?P=q2)).)*)(?P=q2)""", re.S)
_JS_PLURAL = re.compile(r"""\[_\(\s*(?P<q>["'])(?P<s>(?:\\.|(?!(?P=q)).)*)(?P=q)\s*\)\s*,"""
                        r"""\s*_\(\s*(?P<q2>["'])(?P<p>(?:\\.|(?!(?P=q2)).)*)(?P=q2)\s*\)\s*\]""", re.S)
_PY_PLACEHOLDER = re.compile(r"(?<!{){(\d+)}(?!})")
_TPL_PLACEHOLDER = re.compile(r"%\((\w+)\)s")
_TAG = re.compile(r"</?([a-z][a-z0-9]*)\b")
# templates format every translation with %, so a percent sign must be written %%;
# Python strings go through str.format, so their braces must match the source exactly
_BARE_PERCENT = re.compile(r"%(?!\(\w+\)s|%)")
_BRACES = re.compile(r"\{\{|\}\}|\{[^{}]*\}|[{}]")


def _unescape(s: str) -> str:
    return bytes(s, "utf-8").decode("unicode_escape") if "\\" in s else s


def template_strings(plurals: list | None = None) -> set:
    """The texts wrapped in the templates; `plurals` gets each ngettext's (one, other)."""
    out = set()
    for f in glob.glob(os.path.join(TEMPLATES, "*.html")):
        src = open(f, encoding="utf-8").read()
        for m in _TEMPLATE_CALL.finditer(src):
            out.add(_unescape(m.group("s")))
        for m in (*_TEMPLATE_PLURAL.finditer(src), *_JS_PLURAL.finditer(src)):
            pair = (_unescape(m.group("s")), _unescape(m.group("p")))
            out.update(pair)
            if plurals is not None:
                plurals.append(pair)
    return out


def python_strings(plurals: list | None = None) -> set:
    """Literal first arguments of _() calls in ser2netweb/**/*.py, both of an ngettext()
    (implicitly concatenated literals are one Constant in the AST)."""
    out = set()
    for f in glob.glob(os.path.join(ROOT, "ser2netweb", "**", "*.py"), recursive=True):
        tree = ast.parse(open(f, encoding="utf-8").read())
        for node in ast.walk(tree):
            name = isinstance(node, ast.Call) and (getattr(node.func, "id", None)
                                                   or getattr(node.func, "attr", None))
            literal = [isinstance(a, ast.Constant) and isinstance(a.value, str) for a in node.args[:2]] \
                if isinstance(node, ast.Call) else []
            if name in ("_", "gettext") and literal[:1] == [True]:
                out.add(node.args[0].value)
            elif name == "ngettext" and literal == [True, True]:
                pair = (node.args[0].value, node.args[1].value)
                out.update(pair)
                if plurals is not None:
                    plurals.append(pair)
    return out


def test_catalog_complete():
    cat = json.load(open(CATALOG, encoding="utf-8"))
    plurals: list = []
    in_templates, in_python = template_strings(plurals), python_strings(plurals)
    used = in_templates | in_python
    assert len(plurals) >= 20, plurals
    for one, other in plurals:   # either is formatted with the same values
        for rx in (_PY_PLACEHOLDER, _TPL_PLACEHOLDER):
            assert sorted(rx.findall(one)) == sorted(rx.findall(other)), (one, other)
    counted = sorted(t for t in used if re.search(r"[a-z]\(s\)", t))
    assert not counted, "a count written as '(s)' (use ngettext):\n  " + "\n  ".join(counted)
    missing = sorted(used - set(cat))
    stale = sorted(set(cat) - used)
    assert not missing, "untranslated strings:\n  " + "\n  ".join(missing[:40])
    assert not stale, "translations nothing uses any more:\n  " + "\n  ".join(stale[:40])
    bad = []
    for en, tr in cat.items():
        if not tr.strip():
            bad.append(f"empty: {en!r}")
        for rx in (_PY_PLACEHOLDER, _TPL_PLACEHOLDER):
            if sorted(rx.findall(en)) != sorted(rx.findall(tr)):
                bad.append(f"placeholders differ: {en!r} -> {tr!r}")
        if sorted(_TAG.findall(en)) != sorted(_TAG.findall(tr)):
            bad.append(f"HTML tags differ: {en!r} -> {tr!r}")
        if en in in_templates and (_BARE_PERCENT.search(en) or _BARE_PERCENT.search(tr)):
            bad.append(f"a template string needs %% for a percent sign: {en!r} -> {tr!r}")
        if en in in_python and sorted(_BRACES.findall(en)) != sorted(_BRACES.findall(tr)):
            bad.append(f"braces differ (str.format): {en!r} -> {tr!r}")
    assert not bad, "\n  ".join(bad[:40])
    print(f"catalog: {len(used)} strings ({len(plurals)} with a count, both forms), all "
          "translated, placeholders and tags kept  OK")


# Turkish forms the catalog doesn't use: the formal address (the UI says "seç", not "seçin")...
_FORMAL = re.compile(r"""\b(?:\w+(?:ınız|iniz|unuz|ünüz|sunuz|sünüz)(?:[ae]|[ıiuü]|[dt][ae]n?|l[ae]|[ıiuü]n)?|istersiniz
    |isterseniz|musunuz|müsünüz|mısınız|misiniz|sizin|size|sizi|(?:aç|ara|aktar|ayarla|bağla|bağlan|bak|bırak|daralt|dene|durdur
    |ekle|gir|göster|indir|işaretle|kaldır|kapat|kaydet|kısıtla|kullan|küçült|paylaş|sadeleştir
    |sakla|sayfala|seç|ver|verme|yap|yaz|yükselt|gönder|iste)y?[ıiuü]n|edin|kaydedin)\b""", re.X | re.I)
# ... and other names of things that have one (skill: yönetici, küme düğümü, günlük ...)
_OTHER_TERMS = re.compile(r"""\b[Aa]dmin['’]?(?:ler|den|in|e|i)\w*|\b[Bb]ir\ (?:operator|admin(?!\ (?:parola|hesa|token)))\b
    |\bcluster\ (?:düğüm|panel)(?<!LAN\ cluster\ düğüm)|\bters\ vekil|\b[Kk]onteyner|\bhata\ aktif|\bModbus\ geçidi
    |\b[Gg]ateway['’]|\byayımla|bit/sn|(?<![.\w-])[Ll]og(?:['’]?(?:[aeu]|[dl]a\w*|u?nda|una|un))?\b(?!\.)""", re.X)


def test_turkish_wording():
    cat = json.load(open(CATALOG, encoding="utf-8"))
    bad = []
    for en, tr in cat.items():
        text = re.sub(r"<[^>]*>|%\(\w+\)s|\{[^{}]*\}", " ", tr)
        for what, rx in (("formal", _FORMAL), ("term", _OTHER_TERMS)):
            m = rx.search(text)
            if m:
                bad.append(f"{what} {m.group(0)!r}: {tr[:90]!r}")
    assert not bad, f"{len(bad)} texts:\n  " + "\n  ".join(bad[:40])

    # a text that names a button, a field or a document names the one that is there
    for en, name in (
            ("This redirect URI starts with http://", cat["Admin TLS (HTTPS)"].split(" (")[0]),
            ("With the max-age set under Admin TLS", cat["Admin TLS (HTTPS)"].split(" (")[0]),
            ("Restart the bus by hand", cat["Restart after bus-off"]),
            ("Once the cause is fixed, flush", cat["Flush"]),
            ("Flush the transmit queue", cat["Flush"]),
            ("Moving from the classic ser2net", "docs/tr/MIGRATING-FROM-SER2NET.md")):
        texts = [tr for k, tr in cat.items() if k.startswith(en)]
        assert len(texts) == 1 and name in texts[0], (name, texts)

    # the diagnosis puts a time phrase that begins in lower case into its sentences
    for en, tr in cat.items():
        if re.search(r"\{\d\}( \(the diagnosis looks back no further\))?\.?$", en):
            assert not re.match(r"\{[12]\} \{0\}|\{0\} başka", tr), tr
    print(f"Turkish: {len(cat)} texts informal, one name for a thing, buttons named as they are  OK")


def test_reason_codes():
    """Every code a job of the console or of the bootloader ends with, and every CAN send
    result, has its words in the pages (the scripts show a code without them as it is)."""
    def read(*path):
        with open(os.path.join(ROOT, "ser2netweb", *path), encoding="utf-8") as f:
            return f.read()
    codes = {"failed", "invalid", "busy", "interrupted", "stopped"}   # (set without an exception)
    for folder in ("sequences", "bootenv"):
        for path in glob.glob(os.path.join(ROOT, "ser2netweb", folder, "*.py")):
            codes |= set(re.findall(r"\b(?:StepFailed|LinkError)\(\s*\"([a-z_]+)\"",
                                    read(folder, os.path.basename(path))))
    assert {"precheck", "identity", "prompt", "timeout", "port"} <= codes, codes
    for name in ("_console_commands.html", "_bootenv_texts.html"):
        missing = sorted(c for c in codes if f"'r_{c}'" not in read("web", "templates", name))
        assert not missing, f"{name}: no words for {missing}"
    results = set(re.findall(r'return "(bad-[a-z]+)"', read("can", "scheduler.py")))
    assert "bad-frame" in results, results
    can = read("web", "templates", "_can_texts.html")
    assert not (missing := sorted(r for r in results if f"'res_{r}'" not in can)), missing
    print(f"words for the {len(codes)} codes a job ends with and for refused CAN frames  OK")


def test_language_registry():
    from ser2netweb.config import UI_LANGUAGES
    assert UI_LANGUAGES == ("auto", *i18n.LANGUAGES), UI_LANGUAGES
    for code in i18n.LANGUAGES:
        if code != i18n.DEFAULT:
            assert os.path.isfile(os.path.join(ROOT, "ser2netweb", "locale", f"{code}.json")), code
    assert i18n.ngettext("%(num)s record", "%(num)s records", 1) == "%(num)s record"
    assert i18n.ngettext("%(num)s record", "%(num)s records", 0) == "%(num)s records"
    print("languages: one list (UI_LANGUAGES derived), a catalog for each; ngettext's forms  OK")


def test_negotiation():
    n = i18n.negotiate
    assert n(None, None) == "en"
    assert n(None, "tr-TR,tr;q=0.9,en;q=0.8") == "tr"
    assert n(None, "de-DE,en;q=0.5,tr;q=0.4") == "en"
    assert n(None, "de-DE,tr;q=0.7") == "tr"
    assert n("en", "tr") == "en", "the visitor's choice wins"
    assert n(None, "tr", default="en") == "en", "a fixed admin default beats the browser"
    assert n("tr", "en", default="en") == "tr"
    assert n("xx", "tr") == "tr", "an unknown cookie is ignored"
    tr = json.load(open(CATALOG, encoding="utf-8"))
    tok = i18n.set_language("tr")
    try:
        assert i18n._("Mappings") == tr["Mappings"] != "Mappings"
    finally:
        i18n.reset(tok)
    assert i18n._("Mappings") == "Mappings", "outside a request: English"
    print("language: cookie > admin default > Accept-Language > English  OK")


def test_missing_catalog_reported():
    assert i18n.missing_catalogs() == [], "every offered language has its catalog"
    real = i18n.LOCALE_DIR
    with tempfile.TemporaryDirectory() as empty:  # a build that left ser2netweb/locale out
        i18n.LOCALE_DIR = empty
        i18n.catalog.cache_clear()
        try:
            assert i18n.missing_catalogs() == ["tr"]
        finally:
            i18n.LOCALE_DIR = real
            i18n.catalog.cache_clear()
    assert i18n.catalog("tr"), "the real catalog loads again"
    print("a language without its catalog is reported (start-up warning)  OK")


def esc(text):
    """As the template autoescape writes it."""
    return str(markupsafe.escape(text))


def banner(page: str) -> str:
    m = re.search(r'<div class="banner error"[^>]*>(.*?)</div>', page, re.S)
    assert m, page[:400]
    return m.group(1)


def test_form_errors(b, tr):
    """A blank or mistyped number, or a value that isn't allowed, is refused in the page's
    language with the field's name — never Python's own text ("invalid literal for int()
    with base 10: ''", "could not convert string to float") or a tuple ("(5, 6, 7, 8)")."""
    form = {"name": "x", "kind": "net", "serial_port": "/dev/ttyUSB-i18n", "network_mode": "server",
            "network_protocol": "raw", "network_bind_ip": "127.0.0.1", "network_port": "4123"}
    whole, number = tr["{0}: enter a whole number."], tr["{0}: enter a number."]
    cases = [
        ({"network_port": ""}, whole.format(tr["Listen port"])),
        ({"network_port": "12x"}, whole.format(tr["Listen port"])),
        ({"serial_baudrate": "custom", "serial_custom_baud": ""}, whole.format(tr["Baud rate"])),
        ({"kind": "serialbridge", "serial_b_port": "/dev/ttyUSB-i18n-b", "serial_b_baudrate": "custom",
          "serial_b_custom_baud": " "}, whole.format(tr["{0} (serial port B)"].format(tr["Baud rate"]))),
        ({"network_mode": "client", "network_remote_host": "10.0.0.9", "network_remote_port": "4001",
          "network_connect_timeout_s": "abc"}, number.format(tr["Connect timeout (s)"])),
        ({"opt_trace_max_mb": "nan", "opt_trace_keep": "3"}, number.format(tr["Trace file size (MB)"])),
        ({"serial_bytesize": "9"}, tr["Data bits must be one of {0}."].format("5, 6, 7, 8")),
    ]
    for change, want in cases:
        st, _, page = b.post("/api/mappings/save", {**form, **change}, htmx=True)
        text = banner(page)
        assert st == 400 and esc(want) in text, (change, text)
        assert not any(raw in text for raw in ("invalid literal", "could not convert", "('", "(5,")), text
    print(f"form errors: {len(cases)} blank / mistyped / not allowed values named in Turkish, "
          "no Python or tuple text  OK")


def test_option_labels(b, tr):
    """Options that were shown as their raw ids: flow control, RTS / DTR on open, roles
    (the role's name stays, as the REST API and the audit log write it; what it may do
    is added in the page's language)."""
    st, _, form = b.get("/api/mappings/form")
    assert st == 200, st
    for value, label in (("none", tr["None"]), ("rtscts", tr["RTS/CTS (hardware)"]),
                         ("keep", tr["Leave as is"]), ("on", tr["On"]), ("off", tr["Off"])):
        assert f'<option value="{value}" ' in form and f">{esc(label)}</option>" in form, (value, label)
    st, _, page = b.get("/settings")
    for role, what in (("admin", "everything"), ("operator", "manage mappings"), ("viewer", "read-only")):
        assert f">{role} ({esc(tr[what])})</option>" in page, role
    print("options: flow control, RTS/DTR and roles labelled in Turkish  OK")


def test_pages():
    tr = json.load(open(CATALOG, encoding="utf-8"))
    users = [{"username": "admin", "password_hash": hash_password("i18n-pass-1"),
              "role": "admin", "pwd_version": 1}]
    with Server({"users": users}) as srv:
        b = Browser(srv.base)
        b.op.addheaders = [("Accept-Language", "tr-TR,tr;q=0.9")]
        st, _, page = b.get("/login")
        assert st == 200 and 'lang="tr"' in page and esc(tr["Sign in"]) in page, page[:300]
        st, _, page = b.post("/login", {"username": "admin", "password": "wrong"})
        assert esc(tr["Invalid username or password."]) in page
        b.login("admin", "i18n-pass-1")
        for path, en in (("/", "Mappings"), ("/settings", "Settings"), ("/settings/audit", "Audit log")):
            st, _, page = b.get(path)
            assert st == 200 and esc(tr[en]) in page, (path, page[:300])
        st, _, page = b.post("/api/mappings/save", {"name": "x", "kind": "net", "serial_port": ""}, htmx=True)
        assert st == 400 and esc(tr["Serial port is required."]) in page, page[page.find("banner"):][:200]
        test_form_errors(b, tr)
        test_option_labels(b, tr)
        classic = (b"connection: &plc\n  accepter: tcp,127.0.0.1,4001\n"
                   b"  connector: serialdev,/dev/ttyUSB9,9600n81\n  options:\n    mdns-name: plc\n")
        st, _, page = b.post("/settings/config/import", {"step": "preview", "mode": "merge"},
                             files={"file": ("ser2net.yaml", classic)})
        assert st == 200 and esc(tr["Import preview"]) in page, page[page.find("banner"):][:300]
        assert esc(tr["not imported (no equivalent here): {0}"].format("mdns-name")) in page
        st, h, _ = b.get("/lang/en?next=/settings")
        assert st == 303 and h.get("Location") == "/settings"
        st, _, page = b.get("/settings")
        assert 'lang="en"' in page and "Settings" in page, "the switch must win over the browser"
        assert b.get("/lang/en?next=https://evil.example/")[1].get("Location") == "/", "open redirect"
        import urllib.request
        req = urllib.request.Request(srv.base + "/api/v1/health", headers={"Accept-Language": "tr"})
        assert json.loads(urllib.request.urlopen(req, timeout=10).read())["status"] == "ok"
        out = srv.output()
        assert tr["Invalid username or password."] not in out and "failed login for 'admin'" in out, \
            "logs must stay English"
        assert "UI translation is missing" not in out, out[:1500]
        print("pages: Turkish by Accept-Language (login, errors, dashboard, settings, audit, "
              "ser2net.yaml import warnings), switch to English sticks, API/logs English  OK")


def main():
    test_catalog_complete()
    test_turkish_wording()
    test_reason_codes()
    test_language_registry()
    test_negotiation()
    test_missing_catalog_reported()
    test_pages()
    print("\nPASS: TR/EN web UI")


if __name__ == "__main__":
    main()
