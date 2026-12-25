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
  * every page of the documentation site has a Turkish twin of the same name (docs/X.md:
    docs/tr/X.md, docs/maintainers/X.md: docs/tr/maintainers/X.md, the guide's pages and the
    use cases as above) and no Turkish page is without its English one; each pair has the same
    shape (front matter or none, the headings' levels in order, each code block's language and
    number of lines, each table's columns and rows: a section or a table row left out fails),
    opens with a language line linking the other page, and links the pages of its own
    language (the Turkish page the Turkish twins);
  * every relative link in the READMEs, docs/**/*.md, CONTRIBUTING.md, SECURITY.md and
    ROADMAP.md leads to a file of the repository, and a link to a heading of a Markdown file
    (#anchor) to a heading that file has (GitHub's anchors); none leads to the title of its
    own page;
  * SECURITY.md's English and Turkish halves name the same settings, files and headers
    (`code`) in each section, the stored secrets with the archive destinations', the boards'
    and the remote nodes'; docs/user-guide/configuration.md names those settings too;
  * CONTRIBUTING.md's two halves name every package of ser2netweb/ (Code layout) and every
    workflow and file the release starts and attaches (Releases);
  * docs/MONITORING.md gives ser2netweb's own default syslog port;
  * every script of tools/ and tests/ that the tools' usage lines, the workflows, the smoke
    test scripts, the guides and CONTRIBUTING.md name is there;
  * the bug report form names the folder labels `ser2netweb --about` prints;
  * the files of the repository that the pages' commands name (/opt/ser2netweb/..., packaging/,
    tools/) exist, and in the user guide and the use cases the pip extras, the archive
    destinations' states, the bootloader's RAM address fallbacks, the notifications' defaults,
    the buttons of a new entry's form and the Modbus example's connection limit match the code.

Pure file checks (no sockets).

Run: python3 tests/packaging/test_docs.py
"""
from __future__ import annotations

import glob
import json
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
# the topic guides' Turkish twins (and docs/tr/REHBER.md)
TR_DOCS = sorted(
    os.path.relpath(p, ROOT).replace(os.sep, "/")
    for pattern in (("docs", "tr", "*.md"), ("docs", "tr", "maintainers", "*.md"))
    for p in glob.glob(os.path.join(ROOT, *pattern))
)
# the user guide and the use cases, one topic per page, each English page with a Turkish twin
TOPICS = {"docs/user-guide": "docs/tr/kilavuz", "docs/use-cases": "docs/tr/use-cases"}
PAGES = sorted(os.path.relpath(p, ROOT).replace(os.sep, "/")
               for folder in (*TOPICS, *TOPICS.values())
               for p in glob.glob(os.path.join(ROOT, *folder.split("/"), "*.md")))
CHECKED = [*READMES, *DOCS, *TR_DOCS, *PAGES, "CONTRIBUTING.md", "SECURITY.md", "ROADMAP.md"]
# [text](target): the target up to a space or the closing parenthesis
LINK = re.compile(r"\]\(([^)\s]+)\)")
# English folder -> the folder of its pages' Turkish twins (website/docs_hooks.py's TWINS; the
# start pages /docs/ and /docs/tr/ are made from one list: tests/packaging/test_site.py)
TWIN_FOLDERS = {"docs": "docs/tr", "docs/maintainers": "docs/tr/maintainers", **TOPICS}
# no page of the site (GitHub's index of docs/), or no twin (the one-page guides' index pages,
# each with its own headings: tests/packaging/test_guide_redirects.py)
UNPAIRED = {"docs/README.md", "docs/GUIDE.md", "docs/tr/REHBER.md"}
FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$")
LANG_LINE = re.compile(r"^\*\*🌐 \[Türkçe\]\(([^)]+)\) · \[English\]\(([^)]+)\)\*\*$")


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


def twin_pairs() -> tuple[list[tuple[str, str]], list[str]]:
    """(English page, its Turkish twin) of every page of the documentation site in TWIN_FOLDERS,
    and the Turkish pages there without an English one."""
    pairs, turkish = [], set()
    for en, tr in TWIN_FOLDERS.items():
        for folder, out in ((en, None), (tr, turkish)):
            for p in glob.glob(os.path.join(ROOT, *folder.split("/"), "*.md")):
                rel = os.path.relpath(p, ROOT).replace(os.sep, "/")
                if rel in UNPAIRED:
                    continue
                if out is None:
                    pairs.append((rel, f"{tr}/{os.path.basename(p)}"))
                else:
                    out.add(rel)
    orphans = sorted(turkish - {t for _e, t in pairs})
    return sorted(pairs), orphans


def structure(text: str) -> dict:
    """A page's shape: its front matter or none, its headings' levels (with their text, for the
    message), each code block's language and number of lines, each table's columns and rows."""
    lines = text.splitlines()
    out: dict = {"front matter": bool(lines) and lines[0] == "---", "headings": [],
                 "code blocks": [], "tables": []}
    fence, size, kind, i = None, 0, "", 0
    while i < len(lines):
        line = lines[i]
        m = FENCE.match(line)
        if fence is None and m:
            fence, size, kind = m.group(1), 0, m.group(2).strip()
        elif fence is not None and m and m.group(1)[0] == fence[0] \
                and len(m.group(1)) >= len(fence) and not m.group(2).strip():
            out["code blocks"].append((kind, size))
            fence = None
        elif fence is not None:
            size += 1
        elif re.match(r"#{1,6} ", line):
            level = len(line) - len(line.lstrip("#"))
            out["headings"].append((level, line.lstrip("#").strip()))
        elif TABLE_RULE.match(line) and i and "|" in lines[i - 1]:
            columns = len(line.strip().strip("|").split("|"))
            rows = 0
            while i + 1 < len(lines) and lines[i + 1].strip() and "|" in lines[i + 1]:
                rows, i = rows + 1, i + 1
            out["tables"].append((columns, rows))
        i += 1
    return out


def first_difference(en: list, tr: list, key=lambda x: x) -> str:
    """Where two lists part (compared by key): the first item that differs, or the one past
    the end of the shorter list."""
    i = next((i for i, (a, b) in enumerate(zip(en, tr)) if key(a) != key(b)),
             min(len(en), len(tr)))
    return f"#{i + 1}: {en[i] if len(en) > i else 'none'} vs {tr[i] if len(tr) > i else 'none'}"


def test_twins():
    pairs, orphans = twin_pairs()
    missing = [tr for _en, tr in pairs if not os.path.exists(os.path.join(ROOT, tr))]
    assert not missing, f"no Turkish twin: {missing}"
    assert not orphans, f"Turkish pages without an English one: {orphans}"
    for en, tr in pairs:
        shape = {lang: structure(read(path)) for lang, path in (("en", en), ("tr", tr))}
        for key, unit in (("front matter", ""), ("headings", " (level, text)"),
                          ("code blocks", " (language, lines)"), ("tables", " (columns, rows)")):
            a, b = shape["en"][key], shape["tr"][key]
            if key == "headings":  # (their levels in order; the text is translated)
                levels = [[n for n, _t in h] for h in (a, b)]
                count = " ".join(f"h{n}: {levels[0].count(n)} vs {levels[1].count(n)}"
                                 for n in sorted(set(levels[0]) | set(levels[1]))
                                 if levels[0].count(n) != levels[1].count(n))
                assert levels[0] == levels[1], f"{tr} ≠ {en}: headings {count or 'in order'}, " \
                    f"first apart {first_difference(a, b, lambda h: h[0])}"
            else:
                assert a == b, f"{tr} ≠ {en}: {key}{unit} " + (
                    f"{a} vs {b}" if key == "front matter" else first_difference(a, b))
        # each page opens with the line that links the other ("🌐 Türkçe · English")
        for page in (en, tr):
            line = next((ln for ln in read(page).splitlines() if ln.startswith("**🌐")), "")
            m = LANG_LINE.match(line)
            assert m, f"{page}: no language line **🌐 [Türkçe](…) · [English](…)**"
            base = os.path.dirname(page)
            got = tuple(os.path.normpath(os.path.join(base, t)).replace(os.sep, "/")
                        for t in m.groups())
            assert got == (tr, en), f"{page}: its language line links {got}, not {(tr, en)}"
    # a page links the pages of its own language (but in its language line)
    crossing = []
    for en, tr in pairs:
        for page, other in ((en, "docs/tr/"), (tr, None)):
            base = os.path.dirname(page)
            for n, line in enumerate(read(page).splitlines(), 1):
                if line.startswith("**🌐"):
                    continue
                for target in LINK.findall(line):
                    path = target.partition("#")[0]
                    if re.match(r"[a-z]+:", target) or not path.endswith(".md"):
                        continue
                    dest = os.path.normpath(os.path.join(base, path)).replace(os.sep, "/")
                    if not dest.startswith("docs/") or dest in UNPAIRED:
                        continue
                    if (dest.startswith(other) if other else not dest.startswith("docs/tr/")):
                        crossing.append(f"{page}:{n}: {target}")
    assert not crossing, "links to a page in the other language:\n  " + "\n  ".join(crossing)
    print(f"every page of the documentation has its Turkish twin ({len(pairs)} pairs): the same "
          "headings, code blocks and tables, linked to each other, each linking its own "
          "language's pages  OK")


def sections(text: str) -> list[tuple[str, str]]:
    """The "### " sections of a text: (heading, body)."""
    parts = re.split(r"^### (.+)$", text, flags=re.M)
    return list(zip(parts[1::2], parts[2::2]))


def halves(rel: str) -> tuple[str, str]:
    """The English and the Turkish half of a file that has both ("## English", "## Türkçe")."""
    en, tr = read(rel).split("\n## Türkçe\n", 1)
    return en.split("\n## English\n", 1)[1], tr


def spans(text: str) -> set[str]:
    """The `code` of a text (one a line break splits with a space)."""
    return {" ".join(s.split()) for s in re.findall(r"`([^`]+)`", text)}


SECRETS = ("history.archive", "bootenv.boards.<id>.credentials", "fleet.nodes[].token")


def test_security_halves():
    en, tr = (sections(h) for h in halves("SECURITY.md"))
    assert len(en) == len(tr), f"SECURITY.md: {len(en)} sections in English, {len(tr)} in Turkish"
    for (head, a), (head_tr, b) in zip(en, tr):
        # (a link's target is each language's own page)
        apart = {s for s in spans(a) ^ spans(b) if not s.startswith("docs/")}
        assert not apart, f"SECURITY.md: only one of {head!r} / {head_tr!r} names {sorted(apart)}"
    for where, text in (("SECURITY.md, English", dict(en)["Stored secrets"]),
                        ("SECURITY.md, Turkish", dict(tr)["Saklanan gizli değerler"]),
                        ("the guide", read("docs/user-guide/configuration.md")),
                        ("the Turkish guide", read("docs/tr/kilavuz/configuration.md"))):
        missing = [s for s in SECRETS if s not in spans(text)]
        assert not missing, f"{where}: the stored secrets lack {missing}"
    print("SECURITY.md: both halves name the same things, and every kind of stored secret  OK")


def test_contributing():
    packages = sorted(os.path.basename(os.path.dirname(p))
                      for p in glob.glob(os.path.join(ROOT, "ser2netweb", "*", "__init__.py")))
    assert {"can", "history", "web"} <= set(packages), packages
    m = re.search(r"for workflow in ([^;]+);", read(".github/workflows/release.yml"))
    assert m, "release.yml: the job that starts the release channels"
    names = [*m.group(1).split(), "docker-hub.yml", "update-manifest.json"]
    for lang, half in zip(("English", "Turkish"), halves("CONTRIBUTING.md")):
        missing = [p for p in packages if f"`ser2netweb/{p}/" not in half]
        assert not missing, f"CONTRIBUTING.md, {lang}: the code layout lacks {missing}"
        missing = [n for n in names if f"`{n}`" not in half]
        assert not missing, f"CONTRIBUTING.md, {lang}: the release steps lack {missing}"
    print(f"CONTRIBUTING.md names every package ({len(packages)}) and what a release starts, "
          "in both languages  OK")


def test_syslog_port():
    from ser2netweb.config import SyslogSettings
    port = SyslogSettings(transport="tls").port
    for page, said in (("docs/MONITORING.md", f"own default is `{port}` for every transport"),
                       ("docs/tr/MONITORING.md", f"her taşımada `{port}`")):
        assert said in " ".join(read(page).split()), f"{page} doesn't say: {said}"
    print("docs/MONITORING.md: the default syslog port is ser2netweb's  OK")


# files other than the repository's own: the Chocolatey package's script
NOT_OURS = {"tools/chocolateyinstall.ps1"}


def test_script_paths():
    found, missing = 0, []
    names = [n for n in CHECKED if n != "ROADMAP.md"]
    for pattern in (("tools", "*", "*.*"), (".github", "**", "*.*"), ("tests", "*.sh")):
        names += [os.path.relpath(p, ROOT).replace(os.sep, "/")
                  for p in glob.glob(os.path.join(ROOT, *pattern), recursive=True)
                  if p.endswith((".py", ".sh", ".ps1", ".yml", ".md"))]
    assert "tools/release/package_repo.py" in names and ".github/workflows/ci.yml" in names
    for name in sorted(set(names)):
        for n, line in enumerate(read(name).splitlines(), 1):
            for path in re.findall(r"(?<![\w./\\-])(?:tools|tests)[/\\][\w./\\-]+\.(?:py|sh|ps1)\b",
                                   line):
                path = path.replace("\\", "/")
                found += 1
                if path not in NOT_OURS and not os.path.isfile(os.path.join(ROOT, path)):
                    missing.append(f"{name}:{n}: {path}")
    assert found > 100, found
    assert not missing, "no such script:\n  " + "\n  ".join(missing)
    print(f"every script the usage lines, workflows and guides name exists ({found})  OK")


def test_bug_report_labels():
    from ser2netweb import cli
    line = next(ln for ln in read(".github/ISSUE_TEMPLATE/bug_report.yml").splitlines()
                if "Known folders are shortened" in ln)
    for part in line.split("Known folders", 1):  # Turkish, English
        labels = set(re.findall(r"`(<\w+>|~)`", part))
        assert labels == set(cli._ROOT_LABELS), (labels, part)
    print("the bug report form names the labels --about prints, in both languages  OK")


def topic_page(name: str) -> tuple[tuple[str, str], tuple[str, str]]:
    """(path, text with single spaces) of a page of the user guide or the use cases, in
    English and Turkish."""
    folder, _sep, page = name.rpartition("/")
    return tuple((rel, " ".join(read(rel).split()))  # type: ignore[return-value]
                 for rel in (f"{folder}/{page}", f"{TOPICS[folder]}/{page}"))


def test_no_link_to_own_title():
    wrong = []
    for rel in PAGES:
        text = read(rel)
        title = next(ln for ln in text.splitlines() if ln.startswith("# "))
        own = f"#{next(iter(anchors(title)))}"
        wrong += [f"{rel}: {t}" for t in LINK.findall(text) if t == own]
    assert not wrong, "links to the page they are on:\n  " + "\n  ".join(wrong)
    print("no link of the guide leads to the title of its own page  OK")


def test_repository_paths():
    """What a source checkout in /opt/ser2netweb is said to hold is in the repository (but
    data/ and lib/, which the first start makes), and so are the paths under packaging/ and
    tools/ (with / or, for Windows, \\)."""
    missing = []
    for rel in CHECKED:
        text = read(rel)
        named = re.findall(r"/opt/ser2netweb/([\w@./-]*\w)", text)
        named = [p for p in named if p.split("/")[0] not in ("data", "lib")]
        named += [p.replace("\\", "/") for p in
                  re.findall(r"(?<![\w./\\-])((?:packaging|tools)[/\\][\w@.\\/-]*\w)", text)]
        missing += [f"{rel}: {p}" for p in sorted(set(named))
                    if not os.path.exists(os.path.join(ROOT, *p.split("/")))]
    assert not missing, "not in the repository:\n  " + "\n  ".join(missing)
    print("the repository's files that the pages name exist  OK")


def test_instance_upgrade_steps():
    """2.9.x's ser2net@.service instances: before one is moved, the page makes what the new
    template unit needs (its User=, the checkout in its WorkingDirectory=, and the
    dependencies, as it starts with --no-bootstrap)."""
    unit = read("packaging/systemd/ser2netweb@.service")
    user, folder = (re.search(rf"(?m)^{k}=(.+)$", unit).group(1)
                    for k in ("User", "WorkingDirectory"))
    assert "--no-bootstrap" in unit
    for rel in ("docs/user-guide/service.md", "docs/tr/kilavuz/service.md"):
        blocks = re.findall(r"```bash\n(.*?)```", read(rel), re.S)
        i = next(i for i, b in enumerate(blocks) if "mv /var/lib/ser2net/line1" in b)
        before = blocks[i - 1]
        for step in ("disable --now ser2net@line1", f"nologin {user}", f"mv /opt/ser2net {folder}",
                     f"{folder}/bootstrap.py", "ser2netweb@.service /etc/systemd/system/"):
            assert step in before, f"{rel}: not before an instance is moved: {step}"
    print("the steps for 2.9.x's instances make what the template unit needs first  OK")


def test_pages_match_code():
    from ser2netweb.bootenv.plan import ADDR_FALLBACKS
    from ser2netweb.config import NOTIFY_DEFAULT_EVENTS

    extras = re.search(r"(?ms)^\[project\.optional-dependencies\]\n(.*?)^\[",
                       read("pyproject.toml"))
    names = re.findall(r"(?m)^([a-z]+) = \[", extras.group(1))
    assert "sftp" in names and "all" in names, names
    for rel, text in topic_page("docs/user-guide/install.md"):
        lacks = [n for n in names if f"`{n}`" not in text]
        assert not lacks, f"{rel}: no pip extra {lacks}"

    states = re.search(r"state\s+\((idle \|[^)]*)\)",
                       read("ser2netweb/history/archive/manager.py")).group(1).split(" | ")
    for rel, text in topic_page("docs/user-guide/rest-api.md"):
        got = re.search(r"`state`: (idle[^;]*);", text)
        assert got and set(re.findall(r"[a-z-]+", re.sub(r"\([^)]*\)", "", got.group(1)))) \
            == set(states), f"{rel}: archive states {got and got.group(1)}, not {states}"

    for rel, text in topic_page("docs/user-guide/bootloader.md"):
        lacks = [a for a in ADDR_FALLBACKS if f"`${{{a}}}`" not in text]
        assert not lacks, f"{rel}: no RAM address fallback {lacks}"

    assert "board_power_off" in NOTIFY_DEFAULT_EVENTS
    en, tr = topic_page("docs/user-guide/features.md")
    for (rel, text), begin, end, event in (
            (en, "On by default:", "Ticked in Settings", "board may be powered off"),
            (tr, "Varsayılan olarak açık olanlar:", "Ayarlar'da istenirse", "kartın gücü kapalı olabilir")):
        default = text.partition(begin)[2].partition(end)[0]
        assert event in default, f"{rel}: on by default lacks {event!r}: {default}"
    print("the pip extras, archive states, RAM address fallbacks and default notifications "
          "are the code's  OK")


def test_use_case_steps():
    """The use cases make a new mapping or bus, whose form has other buttons than an edit's;
    the Modbus one is for several masters, so its example must admit them."""
    catalog = json.loads(read("ser2netweb/locale/tr.json"))
    for name in ("can-over-ethernet", "console-server", "modbus-gateway-mqtt",
                 "rfc2217-virtual-com", "share-serial-port"):
        en, tr = topic_page(f"docs/use-cases/{name}.md")
        for (rel, text), label in ((en, lambda s: s), (tr, catalog.__getitem__)):
            assert label("Create and save as default") in text \
                and label("Apply and save as default") not in text, \
                f"{rel}: not the button of a new entry's form"
    for rel in ("docs/use-cases/modbus-gateway-mqtt.md", "docs/tr/use-cases/modbus-gateway-mqtt.md"):
        body = json.loads(re.search(r"/api/v1/mappings -d '(\{.*?\})'\n", read(rel), re.S).group(1))
        n = body["network"].get("max_connections", 1)
        assert n > 1, f"{rel}: the example admits {n} master"
    print("the use cases name a new entry's buttons and admit several Modbus masters  OK")


def main():
    test_cli_options()
    test_guides_linked()
    test_links()
    test_no_link_to_own_title()
    test_repository_paths()
    test_instance_upgrade_steps()
    test_pages_match_code()
    test_use_case_steps()
    test_twins()
    test_security_halves()
    test_contributing()
    test_syslog_port()
    test_script_paths()
    test_bug_report_labels()
    print("\nPASS: the READMEs and docs/ point at what exists and say what the code does")


if __name__ == "__main__":
    main()
