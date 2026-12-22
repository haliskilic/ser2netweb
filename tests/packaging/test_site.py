"""The project website (tools/build/build_site.py, website/, mkdocs.yml), without MkDocs or the
network; CI's job "website" builds the documentation too and checks every link.

* the landing page, in English and Turkish: the release's version (the release notes, the
  image tag), canonical and hreflang addresses, social preview and search metadata (the
  schema.org data: free, no ratings, no FAQPage; the verification tags only when
  website/site.json has tokens), a Content-Security-Policy that allows this site's files
  only (and connections to its own host), the same platform tabs, use cases (stable #use-* ids), features, comparison, limits
  and questions in both languages, and nothing loaded from another site (`check`);
* every install command on it is one the READMEs or the guides give (the APT and DNF /
  zypper ones come from tools/release/package_repo.py, which the container tests run);
* /llms.txt (llmstxt.org: a title, a summary, sections of links, every documentation page,
  in the groups of the documentation's start page), the IndexNow key file, `changed` (the
  pages that differ from the published ones) and `indexnow` (what it sends), without the
  network;
* the documentation site: every guide in docs/ is in mkdocs.yml's nav and on its start page
  (website/docs_hooks.py), both in the same groups by the reader's intent and in the same
  order, the Turkish ones with every page's Turkish twin and nothing in English, no web
  fonts or repo_url (whose star counter asks api.github.com), links that leave docs/ go to
  GitHub; the one-page guides' old addresses go on to the topic
  pages (the landing page's links too: website/guide-redirects.json), and so do the old
  anchors of the Turkish half of docs/PRIVACY.md (in both languages up to 3.10.0), a page and
  its Turkish twin name each other (hreflang, in the sitemap), llms-full.txt has the English
  pages in the navigation's order with their addresses;
* `merge`: the website goes around a package repository tree without touching it, and is
  refused when a file would take a repository path or one that is there already;
* `check` finds a broken link, a missing #anchor and a script or stylesheet from another
  site;
* the workflows: ci.yml builds and checks it on every pull request (in the gate), the MkDocs
  tools hash-pinned in requirements/docs.txt and nowhere in the application's requirements.

Run: python3 tests/packaging/test_site.py   (stdlib only)
"""
import ast
import json
import os
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools", "build"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools", "release"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._workflows import ROOT, jobs, needs, read, steps

import build_site as bs
import package_repo as pr

VERSION = "9.8.7"


def text(*path):
    with open(os.path.join(ROOT, *path), encoding="utf-8") as fh:
        return fh.read()


def expect_fail(fn, *args, contains=""):
    try:
        fn(*args)
    except SystemExit as e:
        assert e.code == 1, e.code
        return
    raise AssertionError(f"{fn.__name__}{args} did not fail ({contains})")


def built(tmp):
    out = os.path.join(tmp, "web")
    bs.build(out, VERSION, docs=False)
    return out


def schema(page):
    """The page's schema.org graph, by @type."""
    ld = json.loads(re.search(r'<script type="application/ld\+json">\n(.*?)\n</script>',
                              page, re.S).group(1))
    assert ld["@context"] == "https://schema.org"
    return {n["@type"]: n for n in ld["@graph"]}


def test_landing(out):
    en, tr = text(out, "index.html"), text(out, "tr", "index.html")
    texts = json.loads(text("website", "text.json"))
    settings = bs.site_settings()
    for page, lang, url in ((en, "en", bs.SITE_URL), (tr, "tr", bs.SITE_URL + "tr/")):
        assert f'<html lang="{lang}">' in page
        assert "{{" not in page and "}}" not in page, "every placeholder filled"
        assert f'<link rel="canonical" href="{url}">' in page
        assert f'<link rel="alternate" hreflang="en" href="{bs.SITE_URL}">' in page
        assert f'<link rel="alternate" hreflang="tr" href="{bs.SITE_URL}tr/">' in page
        assert f'<meta property="og:image" content="{bs.SITE_URL}assets/social.png">' in page
        assert '<meta name="twitter:card" content="summary_large_image">' in page
        assert '<meta name="description" content="' in page
        assert page.count("<h1>") == 1
        csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', page).group(1)
        assert "default-src 'none'" in csp and "https:" not in csp and "*" not in csp, csp
        assert "'unsafe-inline'" not in csp
        # (connect-src: this site's host only, so an audit can read its robots.txt)
        assert re.search(r"(?:^|; )connect-src 'self'(?:;|$)", csp), csp
        assert re.search(r"<script(?![^>]*(src=|application/ld\+json))", page) is None, \
            "no inline script (the CSP would block it)"
        assert ' style="' not in page, "no inline style (the CSP would block it)"
        # a verification tag for each token website/site.json has, none for an empty one
        for name, key in (("google-site-verification", "google_site_verification"),
                          ("msvalidate.01", "msvalidate_01")):
            token = settings[key]
            assert (f'<meta name="{name}" content="{token}">' in page) if token \
                else name not in page, f"{name}: token {token!r}"
        # the release
        assert f"<strong>{VERSION}</strong>" in page
        assert f'href="https://github.com/{pr.REPOSITORY}/releases/tag/v{VERSION}"' in page
        assert f"ghcr.io/haliskilic/ser2netweb:{VERSION}" in page
        assert f"/releases/download/v{VERSION}/ser2netweb-windows-x64.exe" in page
        # schema.org: one entity for the program, described on the English page (its @id
        # the English address), the Turkish page about the same @id; free, no ratings or
        # reviews (there are none), no FAQPage
        nodes = schema(page)
        app_id = bs.SITE_URL + "#software"
        assert nodes["WebPage"]["@id"] == url and nodes["WebPage"]["inLanguage"] == lang
        assert nodes["WebPage"]["about"] == {"@id": app_id}
        assert nodes["WebSite"]["@id"] == bs.SITE_URL + "#website"
        assert "FAQPage" not in page and "HowTo" not in page
        if lang == "en":
            assert set(nodes) == {"SoftwareApplication", "WebPage", "WebSite", "Person"}
            app = nodes["SoftwareApplication"]
            assert app["@id"] == app_id and app["url"] == bs.SITE_URL
            assert app["inLanguage"] == ["en", "tr"]
            assert app["softwareVersion"] == VERSION and app["offers"]["price"] == "0"
            assert not {"aggregateRating", "review"} & set(app), "never invent ratings"
            assert len(app["featureList"]) == len(texts["en"]["features"])
            assert f"https://github.com/{pr.REPOSITORY}" in app["sameAs"]
            assert "https://pypi.org/project/ser2netweb/" in app["sameAs"]
            assert app["screenshot"]["url"].startswith(bs.SITE_URL + "assets/")
        else:
            assert set(nodes) == {"WebPage", "WebSite", "Person"}, "the program once, in English"
        # every platform's tab, the fingerprint by the repositories' commands
        tabs = re.findall(r'role="tab" id="tab-([a-z]+)"', page)
        assert tabs == ["windows", "debian", "fedora", "macos", "docker", "python", "linux"], tabs
        assert page.count(pr.spaced(pr.FINGERPRINT)) == 2
        # each copy button above its block (never over a command's text), one per block
        assert page.count('<div class="code"><button type="button" class="copy"') == \
            page.count("<pre><code>") > 0
        # one system's commands per copy button: dnf and zypper in blocks of their own
        for block in re.findall(r"<pre><code>(.*?)</code></pre>", page, re.S):
            assert not ("dnf install" in block and "zypper" in block), block
        assert page.count('href="' + ("" if lang == "en" else "../") + 'packages/"') >= 2
        # the sections, with the ids other pages and the READMEs link to
        for sid in ("install", "first-run", "use-cases", "features", "screenshots", "compare",
                    "limits", "faq", "license"):
            assert f'<section id="{sid}"' in page, sid
        for uid, *_ in texts["en"]["use_cases"]:
            assert f'<li id="use-{uid}">' in page, uid
        # the use cases' cards link their pages in the documentation
        for uid, _title, _text, target, _link in texts[lang]["use_cases"]:
            if uid != "from-ser2net":
                card = page.split(f'<li id="use-{uid}">', 1)[1].split("</li>", 1)[0]
                assert f'href="{"" if lang == "en" else "../"}docs/{target[:-3]}/"' in card, card
        assert len(re.findall(r'<ol class="steps"><li>', page)) == 1
        # descriptive link texts only (no "more", "details", "here")
        for link in re.findall(r"<a [^>]*>([^<]*)</a>", page):
            assert link.strip().lower() not in ("more", "details", "here", "ayrıntılar", "daha fazla"), link
    count = {lang: len(re.findall(r"<li><h3><a ", page)) for lang, page in (("en", en), ("tr", tr))}
    assert count["en"] == count["tr"] == 9, count
    assert 'href="docs/MONITORING/"' in en and 'href="../docs/tr/MONITORING/"' in tr
    # the Turkish page links the Turkish twin of each topic guide the English one links
    for key, i in (("use_cases", 3), ("features", 2), ("limits", 2), ("faq", 2)):
        for en_item, tr_item in zip(texts["en"][key], texts["tr"][key]):
            target = en_item[i].partition("#")[0]
            if target.endswith(".md") and "/" not in target and target != "GUIDE.md":
                assert tr_item[i].partition("#")[0] == f"tr/{target}", (key, tr_item[i])
    for pf in bs.platforms(VERSION):
        if not pf["doc"]["en"].startswith("GUIDE.md"):
            assert pf["doc"]["tr"] == f"tr/{pf['doc']['en']}", pf["doc"]
    assert 'href="docs/PRIVACY/"' in en and 'href="../docs/tr/PRIVACY/"' in tr
    assert "(İngilizce)" not in tr, "no page in English from the Turkish page"
    for kind in ('<div class="qa">', "<dt>", '<th scope="row">', '<th scope="col">'):
        assert en.count(kind) == tr.count(kind) > 0, kind
    assert 'id="screenshots"' in en and 'id="screenshots"' in tr
    assert len(re.findall(r'<figure class="gallery-item">', en)) == len(bs.GALLERY)
    assert len(re.findall(r'<figure class="gallery-item">', tr)) == len(bs.GALLERY)
    assert '<dialog class="lightbox" id="lightbox"' in en and '<dialog class="lightbox" id="lightbox"' in tr
    for shot_id, _fn in bs.GALLERY:
        assert os.path.isfile(os.path.join(out, "assets", "shots", f"{shot_id}.png"))
        assert os.path.isfile(os.path.join(out, "assets", "shots", f"{shot_id}-tr.png"))
        assert f'assets/shots/{shot_id}.png' in en
        assert f'../assets/shots/{shot_id}-tr.png' in tr
    # links into the one-page guide go to the topic page the section is on now
    assert 'href="docs/user-guide/features/#serial-and-network"' in en
    assert 'href="../docs/tr/kilavuz/features/#seri-port-ve-ağ"' in tr
    assert 'href="docs/user-guide/install/"' in en and 'href="../docs/tr/kilavuz/install/"' in tr
    assert "docs/GUIDE/" not in en and "docs/tr/REHBER/" not in tr
    assert 'href="tr/" hreflang="tr"' in en and 'href="../" hreflang="en"' in tr
    nf = text(out, "404.html")
    assert f'href="{bs.BASE_PATH}tr/"' in nf and "noindex" in nf
    sitemap = text(out, "sitemap.xml")
    assert f"<loc>{bs.SITE_URL}docs/sitemap.xml</loc>" in sitemap
    # the landing pages' <lastmod>: the last change of their sources (or of the release they
    # show); none where git can't tell (a shallow clone)
    pages = text(out, "sitemap-pages.xml")
    date = bs.landing_date(VERSION)
    for loc in ("", "tr/"):
        want = f"<loc>{bs.SITE_URL}{loc}</loc>" + (f"<lastmod>{date}</lastmod>" if date else "</url>")
        assert want in pages, (want, pages)
    assert f"<loc>{bs.SITE_URL}packages/</loc></url>" in pages
    assert bs.landing_date(VERSION, root=os.path.dirname(out)) is None, "not a clone: no date"
    assert not [f for f in bs.files(out) if f.split("/")[-1].startswith(".")], \
        "no hidden file: upload-pages-artifact leaves them out"
    assert set(texts["en"]) == set(texts["tr"]), set(texts["en"]) ^ set(texts["tr"])
    ids = {p["id"] for p in bs.platforms(VERSION)}
    blocks = {b for p in bs.platforms(VERSION) for b, _ in p["blocks"] if b}
    for lang in bs.LANGUAGES:
        assert set(texts[lang]["platforms"]) == ids, lang
        assert set(texts[lang]["blocks"]) == blocks, lang
        assert [u[0] for u in texts[lang]["use_cases"]] == [u[0] for u in texts["en"]["use_cases"]]
        for key in ("features", "faq", "limits", "compare_rows", "first_run", "path"):
            assert len(texts[lang][key]) == len(texts["en"][key]), (lang, key)
    for f in os.listdir(os.path.join(out, "assets")):
        assert not f.endswith((".woff", ".woff2", ".ttf", ".otf")), "system fonts only"
    for path in bs.files(out):
        assert not bs.reserved(path), path
    # png_size and screenshots_html reject invalid inputs cleanly
    bad_png = os.path.join(os.path.dirname(out), "not-a-png.bin")
    bs.write(bad_png, "not a png")
    expect_fail(bs.png_size, bad_png, contains="not a PNG")
    expect_fail(bs.screenshots_html, {"screenshots": [["no-such-shot", "t", "c", "a"]]},
                "en", "", contains="unknown screenshot id")
    print("landing page: English and Turkish, the release's version, metadata, CSP, tabs, "
          "sections  OK")


def test_verification():
    texts = json.loads(text("website", "text.json"))
    template = text("website", "page.html")
    settings = dict(bs.site_settings(), google_site_verification="Abc_123-x",
                    msvalidate_01="0123ABCD")
    for lang in bs.LANGUAGES:
        page = bs.landing(lang, VERSION, texts, template, settings)
        assert '<meta name="google-site-verification" content="Abc_123-x">' in page
        assert '<meta name="msvalidate.01" content="0123ABCD">' in page
        assert page.index("google-site-verification") < page.index("</head>")
    assert bs.verification({"google_site_verification": "", "msvalidate_01": ""}) == ""
    # a token that isn't one, or a key that isn't one, is refused
    real = bs.SOURCE
    with tempfile.TemporaryDirectory() as tmp:
        bs.SOURCE = tmp
        try:
            for bad in ({"google_site_verification": 'x" onload="y', "indexnow_key": "k" * 32},
                        {"indexnow_key": "short"}, {"indexnow_key": "no spaces allowed here"}):
                bs.write(os.path.join(tmp, "site.json"), json.dumps(bad))
                expect_fail(bs.site_settings, contains=str(bad))
        finally:
            bs.SOURCE = real
    print("verification meta tags: only with a token, in <head>; a bad token refused  OK")


def test_llms_and_indexnow(out):
    llms = text(out, "llms.txt")
    lines = llms.splitlines()
    assert lines[0] == "# ser2netweb" and lines[2].startswith("> ") and "ser2netweb" in lines[2]
    assert "not the classic ser2net" in lines[2]
    assert f"Latest release: {VERSION}." in llms
    # the install commands as the guide gives them (Homebrew needs the tap trusted first)
    assert "`brew trust haliskilic/tap` then `brew install haliskilic/tap/ser2netweb`" in llms
    sections = [ln[3:] for ln in lines if ln.startswith("## ")]
    assert sections[0] == "Start" and sections[-1] == "Optional", sections
    links = [ln for ln in lines if ln.startswith("- ")]
    for ln in links:
        assert re.fullmatch(r"- \[[^\]]+\]\(https://[^)\s]+\)(: .+)?", ln), ln
    for name, _title, _text in bs.doc_pages():
        assert f"({bs.SITE_URL}{bs.doc_url(name)})" in llms, name
    # the documentation's pages in the groups of its start page, each group a section
    groups = [heading for heading, _pages in bs.doc_groups()]
    assert groups[0] == "Get started" and len(groups) == 6, groups
    i = sections.index("Documentation")
    assert sections[i + 1:i + 1 + len(groups)] == groups, sections
    assert f"({bs.SITE_URL}tr/)" in llms
    # the whole English documentation in one file (Optional), each page also as Markdown
    optional = llms.split("\n## Optional\n", 1)[1]
    assert f"]({bs.SITE_URL}llms-full.txt)" in optional
    assert f"{bs.SITE_URL}docs/user-guide/install.md for {bs.SITE_URL}docs/user-guide/install/" \
        in llms
    # the use cases: their pages in the documentation (the landing page's cards link them too)
    cases = json.loads(text("website", "text.json"))["en"]["use_cases"]
    for uid, title, _text, target, _link in cases:
        if uid != "from-ser2net":
            assert target.startswith("use-cases/"), (uid, target)
            assert f"- [{title}]({bs.SITE_URL}docs/{target[:-3]}/)" in llms, uid
    # the IndexNow key at the site's root
    key = bs.site_settings()["indexnow_key"]
    assert text(out, f"{key}.txt") == key
    # the sitemaps' pages; `changed`: the ones whose file differs from what is served
    urls = bs.sitemap_urls(out)
    assert urls[:2] == [bs.SITE_URL, bs.SITE_URL + "tr/"], urls
    served = {bs.SITE_URL: text(out, "index.html").encode()}
    changed = bs.changed(out, fetch=served.get)
    assert bs.SITE_URL not in changed and bs.SITE_URL + "tr/" in changed, changed
    assert "packages/" not in "".join(changed), "a page this tree doesn't have is left out"
    # what is sent: the host, the key and where it is, the addresses
    sent = []
    assert bs.indexnow(changed, key, post=lambda body: sent.append(json.loads(body)) or 202) == 202
    assert sent == [{"host": "haliskilic.github.io", "key": key,
                     "keyLocation": f"{bs.SITE_URL}{key}.txt", "urlList": changed}], sent
    assert bs.indexnow([], key, post=lambda body: sent.append(body) or 500) == 200 and len(sent) == 1
    print("llms.txt (title, summary, link sections, every documentation page), the IndexNow key "
          "file, changed pages and what IndexNow gets  OK")


def test_documented_commands():
    guides = [("docs", "user-guide", f)
              for f in os.listdir(os.path.join(ROOT, "docs", "user-guide"))]
    guides += [("docs", "tr", "kilavuz", f)
               for f in os.listdir(os.path.join(ROOT, "docs", "tr", "kilavuz"))]
    documented = "\n".join(text(*p) for p in (
        ("README.md",), ("README.tr.md",), ("docs", "DOCKER.md"), ("docs", "WINDOWS.md"),
        *guides))
    lines = {ln.split("#", 1)[0].strip() if not ln.lstrip().startswith("#") else ln.strip()
             for ln in documented.splitlines()}
    lines |= {ln.strip() for ln in documented.splitlines()}
    for pf in bs.platforms(VERSION):
        for _block, shown in pf["blocks"]:
            for line in shown:
                line = line.replace(f":{VERSION}", ":latest").strip()
                if line.startswith("# "):
                    continue
                assert line in lines or any(line in d for d in lines), \
                    f"{pf['id']}: `{line}` isn't in the READMEs or the guides"
        for lang in bs.LANGUAGES:
            path = pf["doc"][lang].split("#", 1)[0]
            assert os.path.exists(os.path.join(ROOT, "docs", path)), path
    for family in ("apt", "dnf", "zypper"):
        repos = [p for p in bs.platforms(VERSION) if p["id"] in ("debian", "fedora")]
        assert any(set(pr.commands(family)) <= set(shown) for p in repos
                   for _, shown in p["blocks"]), family
    print("the install tabs give the commands the READMEs and guides give  OK")


# English folder -> the folder of its pages' Turkish twins (website/docs_hooks.py's TWINS)
TWIN_FOLDERS = {"user-guide": "tr/kilavuz", "use-cases": "tr/use-cases",
                "maintainers": "tr/maintainers", "": "tr"}


def turkish(name):
    """The Turkish twin of a page of docs/."""
    folder, _sep, rest = name.rpartition("/")
    return f"{TWIN_FOLDERS[folder]}/{rest}"


def nav_pages(nav):
    """mkdocs.yml's nav as (its top section, the group in it, the page's title, file), in its
    order; a section's index page has the section's title."""
    out, path = [], []
    for line in nav.splitlines():
        m = re.match(r'^( *)- (?:"?(.*?)"?: ?)?([^":]*\.md)?$', line)
        if not m or not (m.group(2) or m.group(3)):
            continue
        depth = (len(m.group(1)) - 2) // 4  # (the top level at 2 spaces, then 4 more each)
        del path[depth:]
        if m.group(3) is None:  # a section
            path.append(m.group(2))
        elif len(path) > 1 or m.group(2) is None and path:
            out.append((path[0], path[1] if len(path) > 1 else "",
                        m.group(2) or path[-1], m.group(3)))
    return out


def test_docs_site():
    cfg = text("mkdocs.yml")
    assert re.search(r"^docs_dir: docs$", cfg, re.M) and re.search(r"^strict: true$", cfg, re.M)
    assert re.search(r"^  font: false$", cfg, re.M), "no Google Fonts"
    assert not re.search(r"^\s*(repo_url|analytics|consent):", cfg, re.M), "no outside requests"
    assert "site_url: https://haliskilic.github.io/ser2netweb/docs/" in cfg
    assert "  - search:\n      lang: [en, tr]" in cfg
    for check in ("anchors", "unrecognized_links", "omitted_files"):
        assert re.search(rf"^  {check}: warn$", cfg, re.M), check
    assert re.search(r"^    omitted_files: warn\b", cfg, re.M), "every guide in the nav"
    stubs = ("GUIDE.md", "tr/REHBER.md")  # the one-page guides: index pages of their headings
    guides = sorted(
        [f for f in os.listdir(os.path.join(ROOT, "docs"))
         if f.endswith(".md") and f not in ("README.md", *stubs)]
        + [f"maintainers/{f}" for f in os.listdir(os.path.join(ROOT, "docs", "maintainers"))
           if f.endswith(".md")]
    )
    pages = sorted(f"{d}/{f}" for d in ("user-guide", "use-cases", "tr/kilavuz", "tr/use-cases",
                                        "tr", "tr/maintainers")
                   for f in os.listdir(os.path.join(ROOT, "docs", *d.split("/")))
                   if f.endswith(".md") and f"{d}/{f}" not in stubs)
    nav = cfg.split("\nnav:\n", 1)[1]
    for name in guides + pages:
        listed_in_nav = f": {name}\n" in nav or name.endswith("/index.md") and f"- {name}\n" in nav
        assert listed_in_nav, f"docs/{name} is not in mkdocs.yml's nav"
    for stub in stubs:
        assert f"\n  /{stub}\n" in cfg.split("\nnot_in_nav: |", 1)[1].split("\n\n")[0] + "\n", stub
        assert stub not in nav, f"{stub} is an index of the old headings, not in the nav"
    hooks = ast.parse(text("website", "docs_hooks.py"))
    groups = next(ast.literal_eval(n.value) for n in hooks.body if isinstance(n, ast.Assign)
                  and getattr(n.targets[0], "id", "") == "GROUPS")
    listed = [p[0] for _en, _tr, group in groups for p in group]
    english = [p for p in pages if not p.startswith("tr/")]
    assert sorted(listed) == sorted(guides + english), \
        f"not once in the start page's groups: {set(listed) ^ set(guides + english)}"
    # the navigation: the start page's groups in its order, with its titles; the Turkish
    # section the same with the Turkish titles and the twins, nothing else
    tree = nav_pages(nav)
    want = [("English", en, title, name) for en, _tr, group in groups
            for name, title, *_ in group]
    assert [t for t in tree if t[0] == "English"] == want, "mkdocs.yml's English nav: GROUPS"
    want = [("Türkçe", tr, tr_title, turkish(name))
            for _en, tr, group in groups for name, _t, _x, tr_title, _tx in group]
    assert [t for t in tree if t[0] == "Türkçe" and t[3] != "tr/index.md"] == want, \
        "mkdocs.yml's Turkish nav: the twins of GROUPS"
    # links that leave docs/ go to GitHub (the hook's function, without MkDocs)
    ns: dict = {"__file__": os.path.join(ROOT, "website", "docs_hooks.py"), "__name__": "hooks"}
    src = text("website", "docs_hooks.py").replace(
        "from mkdocs.structure.files import File, Files", "File = Files = object").replace(
        "from mkdocs.exceptions import PluginError", "PluginError = Exception")
    exec(compile(src, "docs_hooks.py", "exec"), ns)
    gl = ns["github_link"]
    repo = f"https://github.com/{pr.REPOSITORY}"
    assert gl("../packaging/can/80-can.network", "CAN.md") == \
        f"{repo}/blob/main/packaging/can/80-can.network"
    assert gl("../../SECURITY.md#x", "tr/REHBER.md") == f"{repo}/blob/main/SECURITY.md#x"
    assert gl("../../packaging", "maintainers/PACKAGING.md") == f"{repo}/tree/main/packaging"
    for internal in ("GUIDE.md#a", "../DOCKER.md", "screenshots/02-dashboard.png", "#x",
                     "https://example.org/", "mailto:a@b"):
        assert gl(internal, "tr/REHBER.md" if internal.startswith("..") else "GUIDE.md") is None
    # the Turkish pages as lang="tr"; hreflang twins, the Markdown copy, the old guides
    from types import SimpleNamespace
    site = "https://haliskilic.github.io/ser2netweb/docs/"
    config = {"site_url": site, "docs_dir": os.path.join(ROOT, "docs")}
    html = ('<!doctype html>\n<html lang="en" class="no-js"><head></head><body>'
            '<div class="md-search" data-md-component="search" role="dialog"></div></body>')
    out = {}
    for uri, lang in (("tr/REHBER.md", "tr"), ("tr/index.md", "tr"), ("GUIDE.md", "en"),
                      ("user-guide/install.md", "en"), ("tr/use-cases/index.md", "tr"),
                      ("CAN.md", "en"), ("tr/CAN.md", "tr"), ("tr/maintainers/SIGNING.md", "tr"),
                      ("PRIVACY.md", "en")):
        page = SimpleNamespace(file=SimpleNamespace(src_uri=uri))
        out[uri] = ns["on_post_page"](html, page, config)
        assert f'<html lang="{lang}"' in out[uri], uri
    # no <link rel="alternate"> in a page: the theme's script would fetch a sitemap.xml next
    # to each one; the twins are in the sitemap
    assert not any('rel="alternate"' in o for o in out.values())
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/'
           'schemas/sitemap/0.9">' + "".join(
               f"\n    <url>\n         <loc>{site}{u}</loc>\n         <lastmod>2026-12-21</lastmod>"
               "\n    </url>" for u in ("", "tr/", "GUIDE/", "user-guide/install/",
                                      "tr/kilavuz/install/", "use-cases/", "tr/use-cases/", "CAN/",
                                      "tr/CAN/", "maintainers/SIGNING/",
                                      "tr/maintainers/SIGNING/", "DOCKER/", "tr/REHBER/"))
           + "\n</urlset>")
    nav_srcs = ["index.md", "tr/index.md", "user-guide/install.md", "tr/kilavuz/install.md",
                "use-cases/index.md", "tr/use-cases/index.md", "CAN.md", "tr/CAN.md",
                "maintainers/SIGNING.md", "tr/maintainers/SIGNING.md", "DOCKER.md"]
    got = ns["sitemap"](xml, site, True, nav_srcs)
    assert "GUIDE/" not in got and "REHBER/" not in got and got.count("<url>") == 11, got
    assert 'xmlns:xhtml="http://www.w3.org/1999/xhtml"' in got

    def alternates(loc):
        block = got.split(f"<loc>{site}{loc}</loc>")[1].split("</url>")[0]
        return dict(re.findall(r'hreflang="([^"]+)" href="([^"]+)"', block))

    for en, tr in (("", "tr/"), ("user-guide/install/", "tr/kilavuz/install/"),
                   ("use-cases/", "tr/use-cases/"), ("CAN/", "tr/CAN/"),
                   ("maintainers/SIGNING/", "tr/maintainers/SIGNING/")):
        want = {"en": site + en, "tr": site + tr, "x-default": site + en}
        assert alternates(en) == alternates(tr) == want, (en, alternates(en), alternates(tr))
    assert alternates("DOCKER/") == {}, "no hreflang to a twin the sitemap doesn't have"
    assert "<lastmod>2026-12-21</lastmod>" in got.split(f"<loc>{site}CAN/</loc>")[1]
    assert "<lastmod>" not in ns["sitemap"](xml, site, False, nav_srcs), \
        "no dates in a shallow clone"
    for uri, script in (("GUIDE.md", "../assets/guide-redirect.js"),
                        ("tr/REHBER.md", "../../assets/guide-redirect.js")):
        assert '<meta name="robots" content="noindex">' in out[uri], uri
        assert f'<script src="{script}" data-guide="{"tr" if "tr/" in uri else "en"}">' in out[uri]
    assert "noindex" not in out["user-guide/install.md"] and "guide-redirect" not in out["CAN.md"]
    # PRIVACY.md was in both languages up to 3.10.0: its Turkish half's anchors go on to its twin
    assert '<script src="../assets/guide-redirect.js" data-guide="PRIVACY.md">' in out["PRIVACY.md"]
    assert "noindex" not in out["PRIVACY.md"] and "guide-redirect" not in out["tr/CAN.md"]
    # a topic guide without front matter gets its start page line as its description, in
    # its language
    from types import SimpleNamespace as NS
    for uri, meta, want in (
            ("CAN.md", {}, "CAN buses in depth (ser2netweb): Setting up a bus, the developer-PC "
                           "client, network protocols, bench results."),
            ("tr/CAN.md", {}, "CAN hatları: ayrıntılı rehber (ser2netweb): Hat kurulumu, "
                              "geliştirici PC'leri için istemci, ağ protokolleri, test sonuçları."),
            ("tr/maintainers/SIGNING.md", {}, "Kod imzalama (ser2netweb): Windows'un "
                                              "çalıştırılabilir dosyasını imzalama."),
            ("user-guide/install.md", {"description": "own"}, "own")):
        pg = NS(file=NS(src_uri=uri, generated_by=None), meta=dict(meta), update_date="")
        ns["on_config"]({})
        ns["on_page_markdown"]("# T\n", pg, config, None)
        assert pg.meta["description"] == want, pg.meta
    # the start pages: the groups as headings in GROUPS' order, the changelog next to the
    # releases; the Turkish one has every page's Turkish twin in the English one's order,
    # with its Turkish title, and nothing in English
    for lang, start, heads in (("en", ns["EN_START"], [g[0] for g in groups]),
                               ("tr", ns["TR_START"], [g[1] for g in groups])):
        body = ns["start_groups"](lang)
        assert re.findall(r"(?m)^## (.+)$", body) == heads, (lang, heads)
        assert "/releases) · [" in start and "/blob/main/CHANGELOG.md) ·" in start, lang
    en_body, tr_body = ns["start_groups"]("en"), ns["start_groups"]("tr")
    assert "İngilizce" not in tr_body and "yalnızca İngilizce" not in ns["TR_START"], \
        "the Turkish start page lists Turkish pages only"
    assert "- **[Docker](DOCKER.md)**: The image" in en_body
    assert "    - [Console server](use-cases/console-server.md): " in en_body, "use cases nested"
    assert "- **[Docker](DOCKER.md)**: İmaj" in tr_body
    assert "- **[Kurulum & Çalıştırma](kilavuz/install.md)**: " in tr_body
    assert "- **[Kişisel veriler](PRIVACY.md)**: " in tr_body
    assert "    - [Konsol sunucusu](use-cases/console-server.md): " in tr_body
    links = [re.findall(r"\]\(([^)]+)\)", body) for body in (en_body, tr_body)]
    assert [f"tr/{t}" for t in links[1]] == [turkish(t) for t in links[0]], links
    with_titles = re.findall(r"\[([^]]+)\]\(([^)]+)\)(?:\*\*)?: (.*)$", tr_body, re.M)
    assert [(t, f"tr/{target}", x) for t, target, x in with_titles] == \
        [(tr_title, turkish(name), tr_text)
         for _en, _tr, group in groups for name, _t, _x, tr_title, tr_text in group]
    # the search dialog has a name, in the page's language
    assert 'role="dialog" aria-label="Search"' in out["user-guide/install.md"]
    assert 'role="dialog" aria-label="Arama"' in out["tr/use-cases/index.md"]
    # first-party CSS for the theme (contrast of code comments, underlined links), nothing
    # loaded from elsewhere; only the open section in each page's navigation
    assert re.search(r"(?m)^extra_css:\n  - assets/docs\.css$", cfg), "extra_css"
    css = text("website", "docs.css")
    assert "url(" not in css and "@import" not in css and "--md-code-hl-comment-color" in css
    assert re.search(r"(?m)^    - navigation\.prune$", cfg), "navigation.prune"
    assert not re.search(r"(?m)^    - navigation\.instant", cfg), "no instant navigation"
    # the addresses: directory URLs, relative to the page
    assert ns["page_url"]("user-guide/index.md") == "user-guide/"
    assert ns["page_url"]("index.md") == ""
    assert ns["page_url"]("user-guide/install.md#docker") == "user-guide/install/#docker"
    assert ns["relative"]("user-guide/install.md#docker", "GUIDE.md") == \
        "../user-guide/install/#docker"
    assert ns["relative"]("tr/kilavuz/index.md", "tr/REHBER.md") == "../kilavuz/"
    js = ns["redirect_script"](ns["load_redirects"]())
    assert '"install--run": "../user-guide/install/"' in js and '"": "../kilavuz/"' in js
    assert '"güvenlik": "../kilavuz/security/"' in js and "location.replace" in js
    privacy = json.loads(re.search(r"var maps = (\{.*?\});\n", js, re.S).group(1))["PRIVACY.md"]
    assert privacy["türkçe"] == "../tr/PRIVACY/", privacy
    assert privacy["host-dışına-neler-çıkar"] == "../tr/PRIVACY/#host-dışına-neler-çıkar"
    assert len(privacy) == 7 and "what-leaves-the-host" not in privacy, privacy
    for page, pair in (("user-guide/x.md", ("user-guide/x.md", "tr/kilavuz/x.md")),
                       ("tr/use-cases/y.md", ("use-cases/y.md", "tr/use-cases/y.md")),
                       ("CAN.md", ("CAN.md", "tr/CAN.md")), ("tr/CAN.md", ("CAN.md", "tr/CAN.md")),
                       ("tr/maintainers/SIGNING.md",
                        ("maintainers/SIGNING.md", "tr/maintainers/SIGNING.md")),
                       ("index.md", ("index.md", "tr/index.md")),
                       ("tr/index.md", ("index.md", "tr/index.md")),
                       ("GUIDE.md", None), ("tr/REHBER.md", None), ("screenshots/x.png", None),
                       ("tr/kilavuz/sub/z.md", None)):
        assert ns["twin"](page) == pair, (page, ns["twin"](page))
    # images: their size, lazily loaded past the top of the page
    article = ('<article><img alt="a" src="../screenshots/02-dashboard.png" />' + "x" * 5000
               + '<img alt="b" src="../screenshots/05-console.png" /></article>')
    fixed = ns["images"](article, "user-guide/index.md", config["docs_dir"])
    assert fixed.count('width="') == 2 and fixed.count('loading="lazy"') == 1, fixed[:300]
    # (src relative to the page's address: user-guide/archives/ for user-guide/archives.md)
    fixed = ns["images"]('<article><img alt="c" src="../../screenshots/11-archive.png" /></article>',
                         "user-guide/archives.md", config["docs_dir"])
    assert 'width="' in fixed and "loading" not in fixed, fixed
    # llms-full.txt: the English pages in the navigation's order, absolute links
    md = {"index.md": "# Docs\n\n[guide](user-guide/index.md#start-here)\n",
          "user-guide/install.md": "---\ntitle: x\n---\n\n**🌐 [Türkçe](../tr/kilavuz/install.md) · "
                              "[English](install.md)**\n\n# Install\n\n[CAN](../CAN.md#a) "
                              "![s](../screenshots/x.png) [here](#b)\n",
          "tr/index.md": "# Belgeler\n", "GUIDE.md": "# Old\n"}
    full = ns["llms_full"](["index.md", "user-guide/install.md", "tr/index.md", "GUIDE.md"], md,
                           site)
    assert full.index(f"Source: {site}\n") < full.index(f"Source: {site}user-guide/install/\n")
    assert f"[guide]({site}user-guide/#start-here)" in full and f"[CAN]({site}CAN/#a)" in full
    assert f"({site}screenshots/x.png)" in full and f"[here]({site}user-guide/install/#b)" in full
    assert "Belgeler" not in full and "# Old" not in full and "Türkçe](" not in full
    assert "title: x" not in full
    print("documentation site: every guide in the nav and on the start page, both in the same "
          "groups, no web fonts, "
          "links out of docs/ to GitHub, the Turkish pages lang=tr, hreflang twins in the "
          "sitemap, the old guides' redirects, image sizes, llms-full.txt  OK")


REPO_MARKERS = ("deb/dists/stable/InRelease", "deb/dists/stable/Release",
                "deb/dists/stable/Release.gpg", "ser2netweb.sources", "ser2netweb.repo",
                f"{pr.KEYRING}.gpg", f"{pr.KEYRING}.asc",
                *(f"rpm/{a}/repodata/repomd.xml{e}" for a in pr.RPM_ARCHES for e in ("", ".asc")))


def fake_repo_tree(root):
    for path in (*REPO_MARKERS, "deb/pool/main/s/ser2netweb/x.deb"):
        bs.write(os.path.join(root, path), f"repository file {path}\n")
    bs.write(os.path.join(root, "packages", "index.html"),
             '<!doctype html><title>p</title><a href="../ser2netweb.repo">r</a>'
             '<a href="../">home</a>')


def test_merge(tmp, web):
    site = os.path.join(tmp, "site")
    fake_repo_tree(site)
    before = {f: bs.digest(os.path.join(site, f)) for f in bs.files(site)}
    merged = os.path.join(tmp, "merged")
    shutil.copytree(site, merged)
    bs.merge(web, merged, docs=False)  # (a web tree without the documentation)
    for f, h in before.items():
        assert bs.digest(os.path.join(merged, f)) == h, f
    assert set(bs.files(merged)) == set(before) | set(bs.files(web))
    # a second merge: every file is there already
    expect_fail(bs.merge, web, merged, False)
    # a web tree with a repository path, or a page the repository tree has
    for bad in ("ser2netweb.repo", "deb/dists/stable/Release", "packages/index.html",
                f"{pr.KEYRING}.gpg"):
        w2 = os.path.join(tmp, "w2")
        shutil.copytree(web, w2)
        bs.write(os.path.join(w2, bad), "x")
        s2 = os.path.join(tmp, "s2")
        shutil.copytree(site, s2)
        expect_fail(bs.merge, w2, s2, False, contains=bad)
        assert {f: bs.digest(os.path.join(s2, f)) for f in bs.files(s2)} == before, bad
        shutil.rmtree(w2)
        shutil.rmtree(s2)
    # not a repository tree, or one without a signature or an architecture's metadata
    expect_fail(bs.merge, web, os.path.join(tmp, "web"), False)
    for marker in REPO_MARKERS:
        s2 = os.path.join(tmp, "s3")
        shutil.copytree(site, s2)
        os.remove(os.path.join(s2, *marker.split("/")))
        expect_fail(bs.merge, web, s2, False, contains=marker)
        shutil.rmtree(s2)
    print("merge: the website around the repository tree, every repository file unchanged; "
          "a repository path or an existing file refused  OK")


def test_check(tmp):
    root = os.path.join(tmp, "c")
    good = ('<!doctype html><title>t</title><link rel="stylesheet" href="a.css">'
            '<a href="sub/#here">x</a><a href="https://example.org/">ext</a>'
            '<link rel="canonical" href="https://haliskilic.github.io/ser2netweb/">'
            '<img src="/ser2netweb/i.png" alt="">')
    bs.write(os.path.join(root, "index.html"), good)
    bs.write(os.path.join(root, "sub", "index.html"), '<h2 id="here">h</h2><a href="../">up</a>')
    bs.write(os.path.join(root, "a.css"), "body{background:url(i.png)}")
    bs.write(os.path.join(root, "i.png"), "png")
    bs.check(root, repositories=False)
    for bad in ('<a href="sub/#nowhere">x</a>', '<a href="missing.html">x</a>',
                '<script src="https://cdn.example.org/x.js"></script>',
                '<link rel="stylesheet" href="//fonts.example.org/f.css">',
                '<img src="https://example.org/i.png" alt="">',
                '<link rel="preconnect" href="https://fonts.gstatic.com">',
                '<iframe src="https://example.org/"></iframe>',
                '<div style="background:url(https://example.org/i.png)"></div>'):
        bs.write(os.path.join(root, "index.html"), good + bad)
        expect_fail(bs.check, root, contains=bad)
    bs.write(os.path.join(root, "index.html"), good)
    bs.write(os.path.join(root, "a.css"), '@import "https://fonts.example.org/f.css";')
    expect_fail(bs.check, root)
    print("check: a broken link or anchor, a resource from another site found  OK")


def test_workflows():
    ci = jobs(read("ci.yml"))
    site = ci["website"]
    assert "website" in needs(ci["ci-ok"])
    assert "pip install --require-hashes --only-binary=:all: -r requirements/docs.txt" in site
    assert "run: python tools/build/build_site.py build web" in site
    assert not any("secrets." in s for s in steps(site))
    req = text("requirements/docs.txt")
    pins = re.findall(r"^([a-z0-9][a-z0-9._-]*)==(\S+) \\$", req, re.M)
    names = {n for n, _ in pins}
    assert {"mkdocs", "mkdocs-material", "pymdown-extensions"} <= names, names
    for block in [b for b in re.split(r"\n(?=[a-z0-9])", req) if "==" in b]:
        assert "--hash=sha256:" in block, block.splitlines()[0]
    for app in ("requirements.txt", "requirements/optional.txt", "requirements/lock.txt",
                "requirements/build.txt", "pyproject.toml"):
        assert "mkdocs" not in text(app).lower(), f"{app}: the docs tools are CI-only"
    print("ci.yml builds and checks the site (in the gate); MkDocs hash-pinned, CI only  OK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        web = built(tmp)
        test_landing(web)
        test_verification()
        test_llms_and_indexnow(web)
        test_documented_commands()
        test_docs_site()
        test_merge(tmp, web)
        test_check(tmp)
        test_workflows()
    print("\nPASS: website")
