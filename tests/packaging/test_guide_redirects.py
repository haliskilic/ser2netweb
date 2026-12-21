"""The one-page guide's old links still land (website/guide-redirects.json).

The user guide was one page (docs/GUIDE.md, docs/tr/REHBER.md) up to 3.9.0 and is a set of
topic pages now (docs/user-guide/, docs/tr/kilavuz/). Links to its sections are everywhere: in
release notes, issues, other sites, installed systems' log messages. So:

  * docs/GUIDE.md and docs/tr/REHBER.md keep every heading of the 3.9.0 guide (68 each, the
    same ids on GitHub and on the site), and each heading links to the page and anchor the
    map gives for it;
  * every anchor of the map leads to a page of the guide that has that heading (GitHub's
    anchors), the topic pages of each language in its own folder;
  * every link into the one-page guide anywhere in the repository (the READMEs, CHANGELOG.md,
    docs/, website/, the code, its templates and texts, packaging/, tools/, tests/) -
    `GUIDE.md#anchor`, `REHBER.md#anchor`, `/docs/GUIDE/#anchor`, `/docs/tr/REHBER/#anchor` -
    names an anchor the map has;
  * the landing page's guide links (tools/build/build_site.py's doc_url) go to the topic
    page itself.

The site's redirect (website/docs_hooks.py: assets/guide-redirect.js) is made from the same
map; tests/packaging/test_site.py checks the script, the build checks every heading id.

Pure file checks (no sockets). Run: python3 tests/packaging/test_guide_redirects.py
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools", "build"))
from tests._server import ROOT
from tests.packaging.test_docs import anchors, read

import build_site as bs

STUBS = {"GUIDE.md": "docs/user-guide/", "tr/REHBER.md": "docs/tr/kilavuz/"}
# a link into the one-page guide: GitHub's file (any path before it) or the site's page
GUIDE_LINK = re.compile(r"(?:(?<![\w.-])|/)(GUIDE|REHBER)(?:\.md#|/#)([^\s)\"'`<>\]]+)")
SCANNED = (".md", ".py", ".html", ".json", ".js", ".sh", ".yml", ".yaml", ".service", ".txt",
           ".spec", ".css", ".toml", ".in", ".cfg")
SKIP_DIRS = {".git", "vendor", "node_modules", "__pycache__", "lib", "dist", "build"}
# made-up anchors of tests about link handling in general, not links into the guide, and the
# placeholder of texts that describe the redirect ("/docs/GUIDE/#anchor")
SYNTHETIC = {("tests/web/test_ui_markup.py", "x"), ("tests/packaging/test_site.py", "a")}
PLACEHOLDER = "anchor"
HEADING = re.compile(r"^(#{1,6}) (.+)$")


def redirects() -> dict[str, dict[str, str]]:
    with open(os.path.join(ROOT, "website", "guide-redirects.json"), encoding="utf-8") as fh:
        data = json.load(fh)
    assert set(data) - {"_"} == set(STUBS), set(data)
    return {k: data[k] for k in STUBS}


def headings(text: str) -> list[tuple[str, int]]:
    """(GitHub anchor, line index) of every heading, fences skipped."""
    out, fence, seen = [], False, {}
    for i, line in enumerate(text.splitlines()):
        if line.startswith(("```", "~~~")):
            fence = not fence
        m = None if fence else HEADING.match(line)
        if m:
            slug = next(iter(anchors(line)))
            n = seen.get(slug, 0)
            seen[slug] = n + 1
            out.append((slug if n == 0 else f"{slug}-{n}", i))
    return out


def test_stubs_keep_every_heading():
    maps = redirects()
    for stub, folder in STUBS.items():
        path = f"docs/{stub}"
        text = read(path)
        lines = text.splitlines()
        heads = headings(text)
        assert len(heads) == 68, f"{path}: {len(heads)} headings, the 3.9.0 guide had 68"
        mapping = maps[stub]
        for slug, i in heads:
            assert slug in mapping, f"{path}: heading #{slug} is not in the map"
            dest = mapping[slug]
            want = posixpath.relpath(f"docs/{dest}".partition("#")[0], posixpath.dirname(path))
            want += ("#" + dest.partition("#")[2]) if "#" in dest else ""
            if i == heads[0][1]:
                continue  # the title: the page says where the guide is now
            body = next((ln for ln in lines[i + 1:] if ln.strip()), "")
            assert f"]({want})" in body, f"{path} #{slug}: links {body!r}, not {want}"
        assert mapping[""] == mapping[heads[0][0]] == f"{folder[len('docs/'):]}index.md"
    print("docs/GUIDE.md and docs/tr/REHBER.md: every heading of the 3.9.0 guide, each "
          "linking to its new place  OK")


def test_targets_exist():
    maps = redirects()
    n = 0
    for stub, folder in STUBS.items():
        for anchor, dest in maps[stub].items():
            path, _sep, target = f"docs/{dest}".partition("#")
            assert path.startswith(folder) and path.endswith(".md"), (stub, anchor, dest)
            assert os.path.isfile(os.path.join(ROOT, path)), (stub, anchor, path)
            if target:
                assert target in anchors(read(path)), f"{stub}#{anchor}: no #{target} in {path}"
            n += 1
    print(f"every anchor of the map leads to a page with that heading ({n})  OK")


def repository_files():
    for folder, dirs, names in os.walk(ROOT):
        rel = os.path.relpath(folder, ROOT).replace(os.sep, "/")
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not (rel == "." and d == "wt")]
        for name in names:
            if name.endswith(SCANNED) or name in ("Dockerfile", "PKGBUILD", "APKBUILD"):
                yield (os.path.join(rel, name) if rel != "." else name).replace(os.sep, "/")


def test_repository_links():
    maps = {"GUIDE": redirects()["GUIDE.md"], "REHBER": redirects()["tr/REHBER.md"]}
    me = os.path.relpath(os.path.abspath(__file__), ROOT).replace(os.sep, "/")
    found, bad = 0, []
    for rel in repository_files():
        if rel == me:
            continue
        try:
            text = read(rel)
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in GUIDE_LINK.finditer(line):
                anchor = urllib.parse.unquote(m.group(2)).rstrip(".,;:")
                if (rel, anchor) in SYNTHETIC or anchor == PLACEHOLDER:
                    continue
                found += 1
                if anchor not in maps[m.group(1)]:
                    bad.append(f"{rel}:{lineno}: {m.group(0)}")
    assert not bad, "links into the one-page guide that the map doesn't know:\n  " + \
        "\n  ".join(bad)
    print(f"every link into the one-page guide in the repository has its place ({found})  OK")


def test_landing_links():
    for stub, mapping in redirects().items():
        for anchor, dest in mapping.items():
            path, sep, target = dest.partition("#")
            page = path[:-len("index.md")] if path.endswith("index.md") else path[:-3] + "/"
            got = bs.doc_url(f"{stub}#{anchor}" if anchor else stub)
            assert got == f"docs/{page}{sep}{target}", (stub, anchor, got)
    print("the landing page's links into the guide go to the topic pages  OK")


def main():
    test_stubs_keep_every_heading()
    test_targets_exist()
    test_repository_links()
    test_landing_links()
    print("\nPASS: the one-page guide's old links land")


if __name__ == "__main__":
    main()
