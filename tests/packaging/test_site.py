"""The project website (tools/build/build_site.py, website/, mkdocs.yml), without MkDocs or the
network; CI's job "website" builds the documentation too and checks every link.

* the landing page, in English and Turkish: the release's version (the release notes, the
  image tag), canonical and hreflang addresses, social preview and search metadata, a
  Content-Security-Policy that allows this site's files only, the same tabs and features in
  both languages, and nothing loaded from another site (`check`);
* every install command on it is one the READMEs or the guides give (the APT and DNF /
  zypper ones come from tools/release/package_repo.py, which the container tests run);
* the documentation site: every guide in docs/ is in mkdocs.yml's nav and on its start page
  (website/docs_hooks.py), no web fonts or repo_url (whose star counter asks api.github.com),
  links that leave docs/ go to GitHub;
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


def test_landing(out):
    en, tr = text(out, "index.html"), text(out, "tr", "index.html")
    for page, lang, url in ((en, "en", bs.SITE_URL), (tr, "tr", bs.SITE_URL + "tr/")):
        assert f'<html lang="{lang}">' in page
        assert "{{" not in page and "}}" not in page, "every placeholder filled"
        assert f'<link rel="canonical" href="{url}">' in page
        assert f'<link rel="alternate" hreflang="en" href="{bs.SITE_URL}">' in page
        assert f'<link rel="alternate" hreflang="tr" href="{bs.SITE_URL}tr/">' in page
        assert f'<meta property="og:image" content="{bs.SITE_URL}assets/social.png">' in page
        assert '<meta name="twitter:card" content="summary_large_image">' in page
        assert '<meta name="description" content="' in page
        csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', page).group(1)
        assert "default-src 'none'" in csp and "https:" not in csp and "*" not in csp, csp
        assert "'unsafe-inline'" not in csp
        assert re.search(r"<script(?![^>]*(src=|application/ld\+json))", page) is None, \
            "no inline script (the CSP would block it)"
        assert ' style="' not in page, "no inline style (the CSP would block it)"
        # the release
        assert f"<strong>{VERSION}</strong>" in page
        assert f'href="https://github.com/{pr.REPOSITORY}/releases/tag/v{VERSION}"' in page
        assert f"ghcr.io/haliskilic/ser2netweb:{VERSION}" in page
        assert f"/releases/download/v{VERSION}/ser2netweb-windows-x64.exe" in page
        ld = json.loads(re.search(r'<script type="application/ld\+json">\n(.*?)\n</script>',
                                  page, re.S).group(1))
        assert ld["softwareVersion"] == VERSION and ld["@type"] == "SoftwareApplication"
        # every channel's tab, the fingerprint by the repositories' commands
        tabs = re.findall(r'role="tab" id="tab-([a-z]+)"', page)
        assert tabs == ["winget", "scoop", "choco", "apt", "dnf", "brew", "aur", "snap",
                        "docker", "pip", "binary"], tabs
        assert page.count(pr.spaced(pr.FINGERPRINT)) == 2
        # one system's commands per copy button: dnf and zypper in blocks of their own
        for block in re.findall(r"<pre><code>(.*?)</code></pre>", page, re.S):
            assert not ("dnf install" in block and "zypper" in block), block
        assert page.count('href="' + ("" if lang == "en" else "../") + 'packages/"') >= 2
    assert re.findall(r'<article class="card">', en) == re.findall(r'<article class="card">', tr)
    assert len(re.findall(r'<article class="card">', en)) == 9
    assert 'href="docs/MONITORING/"' in en and 'href="../docs/MONITORING/"' in tr
    assert 'id="architecture"' in en and 'id="architecture"' in tr
    assert len(re.findall(r'<li class="arch-stage">', en)) == 3
    assert len(re.findall(r'<li class="arch-stage">', tr)) == 3
    assert 'id="screenshots"' in en and 'id="screenshots"' in tr
    assert len(re.findall(r'<figure class="gallery-item">', en)) == len(bs.GALLERY)
    assert len(re.findall(r'<figure class="gallery-item">', tr)) == len(bs.GALLERY)
    assert '<dialog class="lightbox" id="lightbox"' in en and '<dialog class="lightbox" id="lightbox"' in tr
    for shot_id, _fn in bs.GALLERY:
        assert os.path.isfile(os.path.join(out, "assets", "shots", f"{shot_id}.png"))
        assert os.path.isfile(os.path.join(out, "assets", "shots", f"{shot_id}-tr.png"))
        assert f'assets/shots/{shot_id}.png' in en
        assert f'../assets/shots/{shot_id}-tr.png' in tr
    assert 'href="docs/GUIDE/#serial-and-network"' in en
    assert 'href="../docs/tr/REHBER/#seri-port-ve-ağ"' in tr
    assert 'href="tr/" hreflang="tr"' in en and 'href="../" hreflang="en"' in tr
    nf = text(out, "404.html")
    assert f'href="{bs.BASE_PATH}tr/"' in nf and "noindex" in nf
    sitemap = text(out, "sitemap.xml")
    assert f"<loc>{bs.SITE_URL}docs/sitemap.xml</loc>" in sitemap
    assert f"<loc>{bs.SITE_URL}tr/</loc>" in text(out, "sitemap-pages.xml")
    assert not [f for f in bs.files(out) if f.split("/")[-1].startswith(".")], \
        "no hidden file: upload-pages-artifact leaves them out"
    texts = json.loads(text("website", "text.json"))
    assert set(texts["en"]) == set(texts["tr"]), set(texts["en"]) ^ set(texts["tr"])
    assert set(texts["en"]["channel_notes"]) == set(texts["tr"]["channel_notes"]) == {
        c["id"] for c in bs.channels(VERSION)}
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
    print("landing page: English and Turkish, the release's version, metadata, CSP, tabs  OK")


def test_documented_commands():
    documented = "\n".join(text(*p) for p in (
        ("README.md",), ("README.tr.md",), ("docs", "GUIDE.md"), ("docs", "DOCKER.md"),
        ("docs", "WINDOWS.md"), ("docs", "tr", "REHBER.md")))
    lines = {ln.split("#", 1)[0].strip() if not ln.lstrip().startswith("#") else ln.strip()
             for ln in documented.splitlines()}
    lines |= {ln.strip() for ln in documented.splitlines()}
    for ch in bs.channels(VERSION):
        shown = [ln for _, lines in bs.blocks(ch) for ln in lines]
        for line in shown + ch.get("commands_windows", []):
            line = line.replace(f":{VERSION}", ":latest").strip()
            if line.startswith("# "):
                continue
            assert line in lines or any(line in d for d in lines), \
                f"{ch['id']}: `{line}` isn't in the READMEs or the guides"
        for lang in bs.LANGUAGES:
            path = ch["doc"][lang].split("#", 1)[0]
            assert os.path.exists(os.path.join(ROOT, "docs", path)), path
    for family in ("apt", "dnf", "zypper"):
        apt_dnf = [c for c in bs.channels(VERSION) if c["id"] in ("apt", "dnf")]
        assert any(set(pr.commands(family)) <= set(lines) for c in apt_dnf
                   for _, lines in bs.blocks(c)), family
    print("the install tabs give the commands the READMEs and guides give  OK")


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
    guides = sorted(
        [f for f in os.listdir(os.path.join(ROOT, "docs"))
         if f.endswith(".md") and f != "README.md"]
        + [f"maintainers/{f}" for f in os.listdir(os.path.join(ROOT, "docs", "maintainers"))
           if f.endswith(".md")]
    )
    nav = cfg.split("\nnav:\n", 1)[1]
    for name in guides:
        assert f": {name}\n" in nav, f"docs/{name} is not in mkdocs.yml's nav"
    assert ": tr/REHBER.md\n" in nav
    hooks = ast.parse(text("website", "docs_hooks.py"))
    listed = next(ast.literal_eval(n.value) for n in hooks.body if isinstance(n, ast.Assign)
                  and getattr(n.targets[0], "id", "") == "GUIDES")
    assert sorted(g[0] for g in listed) == guides, "every guide on the start page"
    # links that leave docs/ go to GitHub (the hook's function, without MkDocs)
    ns: dict = {"__file__": os.path.join(ROOT, "website", "docs_hooks.py"), "__name__": "hooks"}
    src = text("website", "docs_hooks.py").replace(
        "from mkdocs.structure.files import File, Files", "File = Files = object")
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
    # the Turkish pages as lang="tr"
    from types import SimpleNamespace
    html = '<!doctype html>\n<html lang="en" class="no-js">'
    for uri, lang in (("tr/REHBER.md", "tr"), ("tr/index.md", "tr"), ("GUIDE.md", "en")):
        page = SimpleNamespace(file=SimpleNamespace(src_uri=uri))
        assert f'<html lang="{lang}"' in ns["on_post_page"](html, page, None), uri
    print("documentation site: every guide in the nav and on the start page, no web fonts, "
          "links out of docs/ to GitHub, the Turkish pages lang=tr  OK")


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
        test_documented_commands()
        test_docs_site()
        test_merge(tmp, web)
        test_check(tmp)
        test_workflows()
    print("\nPASS: website")
