"""The READMEs and docs/ point at what exists.

  * every command-line option (ser2netweb/cli.py; but the hidden --service) is in both
    guides' command-line page (docs/user-guide/command-line.md, docs/tr/kilavuz/command-line.md);
  * every guide in docs/ and docs/maintainers/ (plus docs/tr/REHBER.md, the start pages of
    the guide and the use cases in both languages) is linked from the documentation index
    (docs/README.md), and both READMEs (README.md in English, README.tr.md in Turkish) link
    the index, their guide and each other; README.en.md, the English README up to 3.9.0
    (PyPI and older links point to it), leads to README.md; the user guide's pages
    (docs/user-guide/) and the use cases (docs/use-cases/) have Turkish twins of the same names
    (docs/tr/kilavuz/, docs/tr/use-cases/), each linked from its start page;
  * every relative link in the READMEs, docs/**/*.md, CONTRIBUTING.md, SECURITY.md and
    ROADMAP.md leads to a file of the repository, and a link to a heading of a Markdown file
    (#anchor) to a heading that file has (GitHub's anchors).

Pure file checks (no sockets).

Run: python3 tests/packaging/test_docs.py
"""
from __future__ import annotations

import glob
import os
import re

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT

READMES = ("README.md", "README.tr.md", "README.en.md")
DOCS = sorted(
    os.path.relpath(p, ROOT).replace(os.sep, "/")
    for pattern in (("docs", "*.md"), ("docs", "maintainers", "*.md"))
    for p in glob.glob(os.path.join(ROOT, *pattern))
)
TR_DOCS = sorted(os.path.relpath(p, ROOT).replace(os.sep, "/")
                 for p in glob.glob(os.path.join(ROOT, "docs", "tr", "*.md")))
# the user guide and the use cases, one topic per page, each English page with a Turkish twin
TOPICS = {"docs/user-guide": "docs/tr/kilavuz", "docs/use-cases": "docs/tr/use-cases"}
PAGES = sorted(os.path.relpath(p, ROOT).replace(os.sep, "/")
               for folder in (*TOPICS, *TOPICS.values())
               for p in glob.glob(os.path.join(ROOT, *folder.split("/"), "*.md")))
CHECKED = [*READMES, *DOCS, *TR_DOCS, *PAGES, "CONTRIBUTING.md", "SECURITY.md", "ROADMAP.md"]
# [text](target): the target up to a space or the closing parenthesis
LINK = re.compile(r"\]\(([^)\s]+)\)")


def read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def cli_options() -> list[str]:
    """The options the command line (ser2netweb/cli.py) defines, as written in its
    add_argument calls."""
    src = read(os.path.join("ser2netweb", "cli.py"))
    out = []
    for m in re.finditer(r"add_argument\(\s*\"(--[a-z][a-z-]*)\"(.*?)\)\n", src, re.S):
        if "argparse.SUPPRESS" not in m.group(2):
            out.append(m.group(1))
    return out


def anchors(markdown: str) -> set[str]:
    """GitHub's anchors for the headings of a Markdown text: lower case, punctuation
    (emoji too) dropped, spaces as hyphens; a repeated one gets -1, -2 ..."""
    seen: dict[str, int] = {}
    out = set()
    fence = False
    for line in markdown.splitlines():
        if line.startswith("```"):
            fence = not fence
        if fence or not line.startswith("#"):
            continue
        text = line.lstrip("#").strip()
        slug = re.sub(r"[^\w\- ]", "", text.lower().replace("`", "")).replace(" ", "-")
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        out.add(slug if n == 0 else f"{slug}-{n}")
    return out


def test_cli_options():
    opts = cli_options()
    assert "--data-dir" in opts and "--reload" in opts and "--service" not in opts, opts
    for guide in ("docs/user-guide/command-line.md", "docs/tr/kilavuz/command-line.md"):
        text = read(guide)
        missing = [o for o in opts if not re.search(re.escape(o) + r"(?![a-z-])", text)]
        assert not missing, f"{guide} doesn't name the command-line options {missing}"
    print(f"both guides' command-line pages name every command-line option ({len(opts)})  OK")


def test_guides_linked():
    index = read("docs/README.md")
    indexed = [d for d in [*DOCS, *TR_DOCS] if d != "docs/README.md"]
    indexed += [f"{folder}/index.md" for folder in (*TOPICS, *TOPICS.values())]
    indexed += [p for p in PAGES if "use-cases/" in p]
    missing = [d for d in indexed if f"]({d.removeprefix('docs/')}" not in index]
    assert not missing, f"docs/README.md links no {missing}"
    for readme, guides, other in (
            ("README.md", ("docs/GUIDE.md", "docs/user-guide/"), "README.tr.md"),
            ("README.tr.md", ("docs/tr/REHBER.md", "docs/tr/kilavuz/"), "README.md")):
        text = read(readme)
        assert "](docs/README.md" in text, f"{readme} doesn't link docs/README.md"
        assert any(f"]({g}" in text for g in guides), f"{readme} doesn't link {guides[-1]}"
        assert f"]({other})" in text.split("\n", 1)[0], f"{readme}: no link to {other} on top"
        assert "](https://haliskilic.github.io/ser2netweb/" in text, f"{readme}: no link to the site"
    stub = read("README.en.md")
    assert "](README.md)" in stub and len(stub.splitlines()) <= 5, "README.en.md: a stub to README.md"
    # the topic pages: a Turkish twin each, every page on its start page
    for en, tr in TOPICS.items():
        names = {folder: sorted(os.path.basename(p) for p in PAGES if os.path.dirname(p) == folder)
                 for folder in (en, tr)}
        assert names[en] == names[tr], f"{en} and {tr} differ: {set(names[en]) ^ set(names[tr])}"
        for folder in (en, tr):
            start = read(f"{folder}/index.md")
            unlinked = [n for n in names[folder] if n != "index.md" and f"]({n}" not in start]
            assert not unlinked, f"{folder}/index.md links no {unlinked}"
    print(f"docs/README.md links every guide ({len(indexed)}); both READMEs link it; the guide's "
          f"and the use cases' {len(PAGES)} pages are twins in English and Turkish  OK")


def test_links():
    broken = []
    for rel in CHECKED:
        text = read(rel)
        base = os.path.dirname(rel)
        for target in LINK.findall(text):
            if re.match(r"[a-z]+:", target):
                continue  # an URL (https:, mailto:)
            path, _sep, anchor = target.partition("#")
            dest = os.path.normpath(os.path.join(base, path)) if path else rel
            if path and not os.path.exists(os.path.join(ROOT, dest)):
                broken.append(f"{rel}: {target} (no {dest})")
            elif anchor and dest.endswith(".md") and anchor not in anchors(read(dest)):
                broken.append(f"{rel}: {target} (no heading #{anchor} in {dest})")
    assert not broken, "broken links:\n  " + "\n  ".join(broken)
    print(f"every relative link in {len(CHECKED)} files leads somewhere  OK")


def main():
    test_cli_options()
    test_guides_linked()
    test_links()
    print("\nPASS: the READMEs and docs/ point at what exists")


if __name__ == "__main__":
    main()
