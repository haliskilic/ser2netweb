"""The project website on GitHub Pages, https://haliskilic.github.io/ser2netweb/.

    python3 tools/build/build_site.py build OUT [--version X.Y.Z] [--no-docs] [--mkdocs CMD]
        the landing page from website/ (OUT/index.html in English, OUT/tr/index.html in
        Turkish, OUT/404.html, OUT/assets/; website/site.json's verification tokens as meta
        tags), OUT/llms.txt (llmstxt.org: what ser2netweb is and links to the pages, for AI
        assistants), the IndexNow key file OUT/<key>.txt, the documentation site
        (mkdocs.yml: `mkdocs build` into OUT/docs/, the guides in docs/ and docs/tr/, with a
        Markdown copy of every page at its source's path and OUT/llms-full.txt:
        website/docs_hooks.py) and sitemap.xml, then
        `check`. VERSION (default: ser2netweb/__init__.py's) is the latest release the page
        shows, with its release notes, image tags and downloads. --no-docs leaves the
        documentation out (and its links unchecked): tests without MkDocs.
    python3 tools/build/build_site.py check SITE [--no-docs]
        every link, image, script and stylesheet between the pages of SITE resolves to a file
        of SITE, every #anchor to an id of its page (no network: links to other sites are
        not followed), and no page or stylesheet loads anything from another site (no
        fonts, scripts, images or frames from elsewhere: the site makes no third-party
        requests).
    python3 tools/build/build_site.py merge WEB SITE
        WEB (a `build` output) copied into SITE, the package repository tree
        tools/release/package_repo.py built and signed: no file of WEB may exist in SITE or
        have a package repository path (deb/, rpm/, packages/, ser2netweb.sources,
        ser2netweb.repo, the keyring), and every file of SITE is the same afterwards
        (SHA-256 before and after). Then `check` on the whole tree.
    python3 tools/build/build_site.py changed SITE
        the pages of SITE's sitemaps whose file differs from the one the published site serves
        (fetched; one that can't be fetched counts as changed), one address a line: run before
        a deployment, what it changes.
    python3 tools/build/build_site.py indexnow URLS
        the addresses in the file URLS (`changed`'s output) sent to the IndexNow API
        (api.indexnow.org: Bing and the other engines that share it) with website/site.json's
        key, which the site serves at its root; exit status 1 unless it is accepted.

.github/workflows/package-repo.yml publishes the merged tree: the landing page, /docs/ and,
at the paths installed systems use, the APT and DNF / zypper repositories, with their
instructions at /packages/ (tools/release/package_repo.py), and after the deployment sends the
pages it changed to IndexNow. ci.yml builds and checks the site on every pull request.
MkDocs and Material for MkDocs are CI-only tools, pinned with their hashes in
requirements/docs.txt; the landing page itself needs the standard library only.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import html
import json
import os
import posixpath
import re
import shutil
import struct
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import NoReturn

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SOURCE = os.path.join(ROOT, "website")
sys.path.insert(0, os.path.join(ROOT, "tools", "release"))

import package_repo as pr  # (tools/ is not a package)

REPOSITORY = pr.REPOSITORY
GITHUB = f"https://github.com/{REPOSITORY}"
SITE_URL = pr.SITE_URL + "/"
BASE_PATH = urllib.parse.urlsplit(SITE_URL).path  # /ser2netweb/
VERSION = re.compile(r"^v?(\d+\.\d+\.\d+)$")
# the paths of the package repositories (tools/release/package_repo.py build and sign): systems
# that installed from them fetch these, so no page of the site may take one
REPO_PATHS = ("deb/", "rpm/", "packages/", "ser2netweb.sources", "ser2netweb.repo",
              f"{pr.KEYRING}.asc", f"{pr.KEYRING}.gpg")
LANGUAGES = ("en", "tr")
SCREENSHOT = {"en": "docs/screenshots/02-dashboard.png",
              "tr": "docs/screenshots/tr/02-dashboard.png"}
SCREENSHOT_SIZE = (1280, 900)
GALLERY = (
    ("console", "05-console.png"),
    ("history", "08-history.png"),
    ("can-trace", "can-02-trace.png"),
    ("can-signals", "can-04-signals.png"),
    ("bootloader", "12-bootloader.png"),
    ("fleet", "07-fleet.png"),
)
# the guide each language's links go to, with its install section
GUIDE = {"en": "GUIDE.md", "tr": "tr/REHBER.md"}
# the one-page guides' anchors -> the topic pages they went to (website/docs_hooks.py redirects
# the old addresses with it; the landing page links the new ones)
REDIRECTS = os.path.join(SOURCE, "guide-redirects.json")
INDEXNOW = "https://api.indexnow.org/indexnow"


def fail(message: str) -> NoReturn:
    print(f"FAIL: {message}", file=sys.stderr)
    raise SystemExit(1)


def default_version() -> str:
    """The X.Y.Z of ser2netweb/__init__.py (3.13.0 while it is at 3.13.0-rc.1: the page names
    releases only; package-repo.yml passes the released version itself)."""
    with open(os.path.join(ROOT, "ser2netweb", "__init__.py"), encoding="utf-8") as fh:
        m = re.search(r'^__version__ = "([^"]+)"', fh.read(), re.M)
    if not m:
        fail("no __version__ in ser2netweb/__init__.py")
    return m.group(1).split("-", 1)[0]


def guide_redirects() -> dict[str, dict[str, str]]:
    with open(REDIRECTS, encoding="utf-8") as fh:
        return {k: v for k, v in json.load(fh).items() if k.endswith(".md")}


def doc_url(target: str) -> str:
    """docs/ file (with #anchor) -> its address on the documentation site (MkDocs'
    directory URLs: CAN.md -> docs/CAN/, user-guide/index.md -> docs/user-guide/), relative to the
    site's root. A section of the one-page guide (GUIDE.md#usage, tr/REHBER.md#kullanım) is
    the topic page it is on now (website/guide-redirects.json)."""
    path, sep, anchor = target.partition("#")
    moved = guide_redirects().get(path)
    if moved is not None:
        if anchor not in moved:
            fail(f"{target}: no such section of the one-page guide (website/guide-redirects.json)")
        path, sep, anchor = moved[anchor].partition("#")
    if not path.endswith(".md"):
        fail(f"{target}: not a page of docs/")
    stem = path[:-3]
    stem = stem[:-len("index")] if stem == "index" or stem.endswith("/index") else stem + "/"
    return f"docs/{stem}{sep}{anchor}"


# --- the install platforms ------------------------------------------------------------------

def platforms(version: str) -> list[dict]:
    """The install tabs, one per system: its command blocks (the text's label id, the lines:
    as docs/ and the READMEs give them; the APT and DNF / zypper ones from
    tools/release/package_repo.py, which the container tests run), the files a block links
    to, and the guide's section, by language."""
    download = f"{GITHUB}/releases/download/v{version}"
    enable = "sudo systemctl enable --now ser2netweb"
    windows = {"en": "GUIDE.md#windows-package-managers-winget-scoop-chocolatey",
               "tr": "tr/REHBER.md#windows-paket-yöneticileri-winget-scoop-chocolatey"}
    repositories = {"en": "GUIDE.md#package-repositories-apt-dnf-zypper",
                    "tr": "tr/REHBER.md#paket-depoları-apt-dnf-zypper"}
    return [
        {"id": "windows", "release": True, "doc": windows, "blocks": [
            ("winget", ["winget install haliskilic.ser2netweb"]),
            ("scoop", ["scoop bucket add haliskilic https://github.com/haliskilic/scoop-bucket",
                       "scoop install haliskilic/ser2netweb"]),
            ("choco", ["choco install ser2netweb"]),
            ("exe", ["ser2netweb-windows-x64.exe --install-service"])],
         "downloads": {"exe": [("ser2netweb-windows-x64.exe",
                                f"{download}/ser2netweb-windows-x64.exe")]}},
        {"id": "debian", "fingerprint": True, "packages": True, "doc": repositories,
         "blocks": [("", [*pr.commands("apt"), enable])]},
        # (one block each: a copy gives one system's commands)
        {"id": "fedora", "fingerprint": True, "packages": True, "doc": repositories,
         "blocks": [("fedora", [*pr.commands("dnf"), enable]),
                    ("opensuse", [*pr.commands("zypper"), enable])]},
        {"id": "macos", "doc": {"en": "GUIDE.md#homebrew-macos-linux",
                                "tr": "tr/REHBER.md#homebrew-macos-linux"},
         "blocks": [("", ["brew trust haliskilic/tap", "brew install haliskilic/tap/ser2netweb",
                          "brew services start ser2netweb"])]},
        {"id": "docker", "doc": {"en": "DOCKER.md", "tr": "tr/DOCKER.md"}, "blocks": [("", [
            "docker run -d --name ser2netweb --restart unless-stopped --init --stop-timeout 180 \\",
            "  -p 8080:8080 -p 4001:4001 \\",
            "  --device /dev/serial/by-id/usb-FTDI_...-if00-port0:/dev/ttyUSB0 \\",
            "  --log-opt max-size=10m --log-opt max-file=3 \\",
            "  -v ser2net-data:/data \\",
            f"  ghcr.io/haliskilic/ser2netweb:{version}"])]},
        {"id": "python", "doc": {"en": "GUIDE.md#pipx--pip", "tr": "tr/REHBER.md#pipx--pip"},
         "blocks": [("", ["pipx install ser2netweb", "ser2netweb"])]},
        {"id": "linux", "release": True,
         "doc": {"en": "GUIDE.md#standalone-binary-nothing-else-to-install",
                 "tr": "tr/REHBER.md#standalone-binary-başka-hiçbir-şey-kurmak-gerekmez"},
         "blocks": [("binary", ["sudo sh ser2netweb-install.sh"]),
                    ("aur", ["yay -S ser2netweb-bin", enable]),
                    ("snap", ["sudo snap install ser2netweb", "sudo snap connect ser2netweb:raw-usb",
                              "sudo snap start --enable ser2netweb.daemon"])],
         "downloads": {"binary": [(name, f"{download}/{name}") for name in (
             "ser2netweb-linux-x64", "ser2netweb-linux-arm64", "ser2netweb-standalone.service",
             "ser2netweb-install.sh", "SHA256SUMS")]}},
    ]


# --- the landing page -------------------------------------------------------------------------

def esc(text: str) -> str:
    return html.escape(text, quote=True)


def rich(text: str) -> str:
    """Escaped text with `code` in backticks."""
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", esc(text))


def href(target: str, up: str) -> str:
    """A text's link target: an address, an #anchor of the page, or a docs/ page (#anchor)."""
    if target.startswith(("https://", "#")):
        return esc(target)
    return up + esc(doc_url(target))


def code_block(lines: list[str], t: dict) -> str:
    text = "\n".join(lines)
    # (the button first: above the block, before it in the tab order too)
    return (f'<div class="code"><button type="button" class="copy" '
            f'data-copied="{esc(t["copied"])}">{esc(t["copy"])}</button>'
            f'<pre><code>{esc(text)}</code></pre></div>')


def install_tabs(t: dict, lang: str, version: str, up: str) -> str:
    tabs, panels = [], []
    fingerprint = pr.spaced(pr.FINGERPRINT)
    for i, pf in enumerate(platforms(version)):
        pid, text = pf["id"], t["platforms"][pf["id"]]
        selected = "true" if i == 0 else "false"
        tabs.append(f'<button type="button" role="tab" id="tab-{pid}" aria-controls="panel-{pid}" '
                    f'aria-selected="{selected}">{esc(text["label"])}</button>')
        note = rich(text["note"])
        if pf.get("fingerprint"):
            note += f' <code class="fpr">{esc(fingerprint)}</code>'
        body = [f'<h3 class="panel-title">{esc(text["label"])}</h3>', f'<p class="note">{note}</p>']
        for block, lines in pf["blocks"]:
            if block:
                body.append(f'<p class="block-label">{esc(t["blocks"][block])}</p>')
            if block in pf.get("downloads", {}):
                body.append('<p class="downloads">' + " · ".join(
                    f'<a href="{esc(url)}">{esc(name)}</a>' for name, url in pf["downloads"][block])
                    + "</p>")
            body.append(code_block(lines, t))
        more = [f'<a href="{up}{esc(doc_url(pf["doc"][lang]))}">'
                f'{esc(t["guide_prefix"])} {esc(text["doc_title"])}</a>']
        if pf.get("packages"):
            more.append(f'<a href="{up}packages/">{esc(t["repo_page"])}</a>')
        if pf.get("release"):
            more.append(f'<a href="{GITHUB}/releases/tag/v{esc(version)}">{esc(t["binary_all"])}</a>')
        body.append('<p class="more">' + " · ".join(more) + "</p>")
        panels.append(f'<section class="panel" role="tabpanel" id="panel-{pid}" '
                      f'aria-labelledby="tab-{pid}">' + "\n".join(body) + "</section>")
    return ('<div class="tabs" data-tabs>\n<div class="tablist" role="tablist">'
            + "".join(tabs) + "</div>\n" + "\n".join(panels) + "\n</div>")


def signal_path(t: dict) -> str:
    """The hero's figure: what a mapping joins, as text."""
    nodes = "".join(f'<li><span class="path-kind">{esc(kind)}</span><code>{esc(value)}</code>'
                    f'<span class="path-note">{esc(note)}</span></li>'
                    for kind, value, note in t["path"])
    return (f'<figure class="path"><ol>{nodes}</ol>'
            f'<figcaption>{esc(t["path_label"])}</figcaption></figure>')


def first_run(t: dict, lang: str, up: str) -> str:
    steps = "".join(f"<li><h3>{esc(title)}</h3><p>{rich(text)}</p></li>"
                    for title, text in t["first_run"])
    usage = GUIDE[lang] + ("#usage" if lang == "en" else "#kullanım")
    return (f'<div class="steps-col"><ol class="steps">{steps}</ol>'
            f'<p class="more"><a href="{href(usage, up)}">{esc(t["guide_prefix"])} '
            f'{esc(t["first_run_link"])}</a></p></div>')


def use_cases(t: dict, up: str) -> str:
    """Stable ids (#use-<id>): the use-case pages of the documentation replace the targets."""
    items = "".join(
        f'<li id="use-{esc(uid)}"><h3>{esc(title)}</h3><p>{rich(text)}</p>'
        f'<a href="{href(target, up)}">{esc(t["guide_prefix"])} {esc(link)}</a></li>'
        for uid, title, text, target, link in t["use_cases"])
    return f'<ul class="cases">{items}</ul>'


def features(t: dict, up: str) -> str:
    items = "".join(f'<li><h3><a href="{href(target, up)}">{esc(title)}</a></h3>'
                    f"<p>{rich(text)}</p></li>" for title, text, target in t["features"])
    return f'<ul class="features">{items}</ul>'


def compare(t: dict) -> str:
    head = "".join(f'<th scope="col">{esc(c)}</th>' for c in t["compare_columns"])
    rows = []
    for label, *cells in t["compare_rows"]:
        if len(cells) != len(t["compare_columns"]):
            fail(f"website/text.json: the comparison row {label!r} has {len(cells)} cells")
        rows.append(f'<tr><th scope="row">{esc(label)}</th>'
                    + "".join(f"<td>{rich(c)}</td>" for c in cells) + "</tr>")
    return (f'<div class="table-wrap" role="region" aria-label="{esc(t["compare_caption"])}" '
            f'tabindex="0"><table class="compare"><caption>{esc(t["compare_caption"])}</caption>'
            f'<thead><tr><td></td>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def limits(t: dict, up: str) -> str:
    items = "".join(f'<div><dt>{esc(title)}</dt><dd>{rich(text)} '
                    f'<a href="{href(target, up)}">{esc(t["guide_prefix"])} {esc(link)}</a></dd></div>'
                    for title, text, target, link in t["limits"])
    return f'<dl class="limits">{items}</dl>'


def faq(t: dict, up: str) -> str:
    """A visible FAQ (no FAQPage markup: Google ended FAQ rich results in 2026)."""
    items = []
    for question, answer, target, link in t["faq"]:
        more = (f' <a href="{href(target, up)}">{esc(t["guide_prefix"])} {esc(link)}</a>'
                if target else "")
        items.append(f'<div class="qa"><h3>{esc(question)}</h3><p>{rich(answer)}{more}</p></div>')
    return '<div class="faq">' + "".join(items) + "</div>"


def png_size(path: str) -> tuple[int, int]:
    """Read width and height from a PNG IHDR chunk (stdlib only)."""
    with open(path, "rb") as fh:
        hdr = fh.read(24)
    if len(hdr) < 24 or hdr[:8] != b"\x89PNG\r\n\x1a\n" or hdr[12:16] != b"IHDR":
        fail(f"{path}: not a PNG image")
    w, h = struct.unpack(">II", hdr[16:24])
    return int(w), int(h)


def gallery_source(lang: str, filename: str) -> str:
    parts = ("docs", "screenshots", filename) if lang == "en" else (
        "docs", "screenshots", "tr", filename)
    return os.path.join(ROOT, *parts)


def gallery_asset_name(shot_id: str, lang: str) -> str:
    return f"{shot_id}.png" if lang == "en" else f"{shot_id}-tr.png"


def screenshots_html(t: dict, lang: str, up: str) -> str:
    by_id = dict(GALLERY)
    items = []
    for shot_id, title, caption, alt in t["screenshots"]:
        if shot_id not in by_id:
            fail(f"website/text.json: unknown screenshot id {shot_id!r}")
        src_path = gallery_source(lang, by_id[shot_id])
        w, h = png_size(src_path)
        link = f'{up}assets/shots/{gallery_asset_name(shot_id, lang)}'
        items.append(
            f'<figure class="gallery-item">'
            f'<a class="gallery-link" href="{esc(link)}" data-title="{esc(title)}" '
            f'data-caption="{esc(caption)}">'
            f'<img src="{esc(link)}" width="{w}" height="{h}" loading="lazy" decoding="async" '
            f'alt="{esc(alt)}"></a>'
            f'<figcaption><strong>{esc(title)}</strong><span>{esc(caption)}</span></figcaption>'
            f"</figure>"
        )
    return '<div class="gallery">' + "\n".join(items) + "</div>"


def site_settings() -> dict:
    """website/site.json: the search engines' verification tokens (empty: no tag) and the
    IndexNow key."""
    with open(os.path.join(SOURCE, "site.json"), encoding="utf-8") as fh:
        settings = json.load(fh)
    for name in ("google_site_verification", "msvalidate_01"):
        if not re.fullmatch(r"[A-Za-z0-9_-]*", settings.get(name, "")):
            fail(f"website/site.json: {name} is not a verification token")
    if not re.fullmatch(r"[A-Za-z0-9-]{8,128}", settings.get("indexnow_key", "")):
        fail("website/site.json: indexnow_key is not an IndexNow key (8 to 128 of a-z A-Z 0-9 -)")
    return settings


def verification(settings: dict) -> str:
    """The verification meta tags of the tokens that are set (Search Console, Bing)."""
    tags = [(name, settings.get(key, "")) for name, key in (
        ("google-site-verification", "google_site_verification"),
        ("msvalidate.01", "msvalidate_01"))]
    return "".join(f'<meta name="{name}" content="{esc(token)}">\n' for name, token in tags if token)


def json_ld(texts: dict, lang: str, version: str, url: str) -> str:
    """What the page is about, as schema.org data: the program (free, no ratings: there are
    none to give), the page, the site and its author. One entity for the program, described
    once, on the English page (its @id the English address); the Turkish page is about the
    same @id. No FAQPage: Google ended FAQ rich results."""
    t, en = texts[lang], texts["en"]
    app_id, site_id, author_id = SITE_URL + "#software", SITE_URL + "#website", SITE_URL + "#author"
    page = {"@type": "WebPage", "@id": url, "url": url, "name": t["title"],
            "description": t["description"], "inLanguage": lang,
            "isPartOf": {"@id": site_id}, "about": {"@id": app_id},
            "primaryImageOfPage": SITE_URL + "assets/social.png"}
    site = {"@type": "WebSite", "@id": site_id, "url": SITE_URL, "name": "ser2netweb",
            "inLanguage": list(LANGUAGES), "publisher": {"@id": author_id}}
    author = {"@type": "Person", "@id": author_id, "name": "Halis KILIÇ",
              "url": "https://github.com/haliskilic"}
    graph: list[dict] = [page, site, author]
    if lang == "en":
        graph.insert(0, {
            "@type": "SoftwareApplication", "@id": app_id,
            "name": "ser2netweb", "url": SITE_URL, "description": en["description"],
            "applicationCategory": "UtilitiesApplication",
            "applicationSubCategory": "Serial-to-network bridge",
            "operatingSystem": en["operating_system"], "softwareVersion": version,
            "softwareRequirements": en["software_requirements"],
            "featureList": [f"{title}: {text}".replace("`", "")
                            for title, text, _ in en["features"]],
            "screenshot": {"@type": "ImageObject",
                           "url": SITE_URL + "assets/" + screenshot_name("en"),
                           "caption": en["screenshot_caption"]},
            "image": SITE_URL + "assets/social.png",
            "license": "https://www.gnu.org/licenses/agpl-3.0.html",
            "isAccessibleForFree": True,
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
            "downloadUrl": f"{GITHUB}/releases/tag/v{version}",
            "installUrl": SITE_URL + "#install",
            "releaseNotes": f"{GITHUB}/releases/tag/v{version}",
            "sameAs": [GITHUB, "https://pypi.org/project/ser2netweb/"],
            # (the program's own languages: its web UI is in both)
            "inLanguage": list(LANGUAGES), "author": {"@id": author_id},
        })
    data = {"@context": "https://schema.org", "@graph": graph}
    # (</ can't end the script element early: json.dumps escapes no "/", so do it here)
    return json.dumps(data, ensure_ascii=False, indent=1).replace("</", "<\\/")


def render(template: str, values: dict[str, str]) -> str:
    def value(m: re.Match) -> str:
        if m.group(1) not in values:
            fail(f"website/page.html: no value for {{{{{m.group(1)}}}}}")
        return values[m.group(1)]
    return re.sub(r"\{\{(\w+)\}\}", value, template)


def landing(lang: str, version: str, texts: dict, template: str,
            settings: dict | None = None) -> str:
    t = texts[lang]
    other = "tr" if lang == "en" else "en"
    up = "" if lang == "en" else "../"
    url = SITE_URL if lang == "en" else SITE_URL + "tr/"
    guide = GUIDE[lang]
    plain = ("title", "description", "social_alt", "skip", "nav_label", "nav_install",
             "nav_use_cases", "nav_compare", "nav_faq", "nav_docs", "other_language",
             "theme_button", "theme_auto", "theme_light", "theme_dark", "headline", "lead", "who",
             "cta_install", "cta_docs", "cta_github", "latest", "release_notes", "install_title",
             "install_intro", "install_all", "install_all_link", "first_run_title",
             "screenshot_alt", "screenshot_caption", "use_cases_title", "features_title",
             "screenshots_title", "screenshots_intro", "lightbox_label", "lightbox_close",
             "compare_title", "compare_intro", "compare_note", "limits_title", "faq_title",
             "license_title", "license_text", "license_link", "commercial_link", "sponsor_link",
             "footer_privacy", "footer_packages", "footer_privacy_doc")
    values = {key: esc(t[key]) for key in plain}
    values.update({
        "lang": lang, "url": url, "url_en": SITE_URL, "url_tr": SITE_URL + "tr/",
        "locale": t["locale"], "locale_other": texts[other]["locale"],
        "social": SITE_URL + "assets/social.png", "up": up, "home": up or "./",
        "verification": verification(settings if settings is not None else site_settings()),
        "json_ld": json_ld(texts, lang, version, url), "github": GITHUB,
        "docs": up + ("docs/" if lang == "en" else "docs/tr/"),
        "other_href": "tr/" if lang == "en" else "../", "other_lang": other,
        "version": esc(version), "release_url": f"{GITHUB}/releases/tag/v{esc(version)}",
        "path": signal_path(t),
        "install_tabs": install_tabs(t, lang, version, up),
        "install_all_href": href(guide + ("#install--run" if lang == "en"
                                          else "#kurulum--çalıştırma"), up),
        "first_run": first_run(t, lang, up),
        "screenshot": up + "assets/" + screenshot_name(lang),
        "screenshot_w": str(SCREENSHOT_SIZE[0]), "screenshot_h": str(SCREENSHOT_SIZE[1]),
        "use_cases": use_cases(t, up), "features": features(t, up),
        "screenshots": screenshots_html(t, lang, up), "compare": compare(t),
        "limits": limits(t, up), "faq": faq(t, up),
        "license_href": href(guide + ("#license" if lang == "en" else "#lisans"), up),
        "commercial_href": f"{GITHUB}/blob/main/COMMERCIAL_LICENSE.md",
        "privacy_href": up + ("docs/PRIVACY/" if lang == "en" else "docs/tr/PRIVACY/"),
    })
    return render(template, values)


# --- llms.txt and IndexNow ----------------------------------------------------------------------

def doc_groups() -> list[tuple[str, list[tuple[str, str, str]]]]:
    """(heading, [(file, title, description)]) of the documentation's groups of pages, in
    English, as its start page lists them (website/docs_hooks.py's GROUPS, read without
    MkDocs)."""
    with open(os.path.join(SOURCE, "docs_hooks.py"), encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "GROUPS":
            return [(heading, [tuple(p[:3]) for p in pages])
                    for heading, _tr, pages in ast.literal_eval(node.value)]
    fail("website/docs_hooks.py: no GROUPS")


def doc_pages() -> list[tuple[str, str, str]]:
    """(file, title, description) of the documentation's pages, group by group."""
    return [page for _heading, pages in doc_groups() for page in pages]


def llms_txt(texts: dict, version: str) -> str:
    """/llms.txt (llmstxt.org): what ser2netweb is, then links to the pages that say more,
    for AI assistants and agents that read a site's index before its pages."""
    t = texts["en"]
    lines = [
        "# ser2netweb", "",
        "> ser2netweb is a free, open-source serial-to-network bridge with a web UI, for "
        "Windows, Linux and macOS. It shares RS-232 / RS-485 and USB-serial ports over raw "
        "TCP, telnet, RFC 2217, UDP or a Modbus RTU-TCP gateway, and USB-CAN adapters "
        "(SocketCAN, Kvaser) as network CAN buses, managed in a browser or through a REST "
        "API. At its MCP endpoint (/mcp, off by default) AI assistants can read device output and "
        "the traffic history and, with an assistant token, work on the lines chosen for them "
        "within the token's rights. License: GNU AGPL-3.0 or a commercial license. It "
        "is an independent Python project, not the classic ser2net daemon (whose configuration "
        "files it can import).",
        "",
        f"Latest release: {version}. Install: `winget install haliskilic.ser2netweb` (Windows), "
        "the signed APT and DNF / zypper repositories (Debian, Ubuntu, Raspberry Pi OS, Fedora, "
        "RHEL, openSUSE), `brew trust haliskilic/tap` then "
        "`brew install haliskilic/tap/ser2netweb` (Homebrew on macOS and Linux), "
        "`ghcr.io/haliskilic/ser2netweb` (Docker), `pipx install ser2netweb` (any OS with "
        "Python 3.10+), or the single-file executables of a release. The web UI listens on "
        "127.0.0.1:8080 until an address is chosen; the first screen sets the admin password, "
        "then each serial port becomes a mapping with a TCP port (such as 4001).",
        "", "## Start", "",
        f"- [Project page]({SITE_URL}): what it is, install per platform, first run, use cases, "
        "comparison with ser2net, socat, com0com / hub4com and device servers, limits, FAQ",
        f"- [Install & run]({SITE_URL}{doc_url(GUIDE['en'] + '#install--run')}): every way to "
        "install, what it installs and where it keeps its data",
        f"- [Releases]({GITHUB}/releases): executables, .deb / .rpm packages, release notes",
        "", "## Use cases", "",
    ]
    for _uid, title, text, target, _link in t["use_cases"]:
        lines.append(f"- [{title}]({SITE_URL}{doc_url(target)}): {text.replace('`', '')}")
    lines += ["", "## Documentation", "",
              "Every page of the documentation is also served as Markdown at the path of its "
              f"source: {SITE_URL}docs/user-guide/install.md for "
              f"{SITE_URL}docs/user-guide/install/, {SITE_URL}docs/user-guide/index.md for "
              f"{SITE_URL}docs/user-guide/. The sections below are its pages grouped as on its "
              f"start page, {SITE_URL}docs/, by what the reader wants to do."]
    for heading, pages in doc_groups():
        lines += ["", f"## {heading}", ""]
        for name, title, text in pages:
            lines.append(f"- [{title}]({SITE_URL}{doc_url(name)}): {text}")
    lines += ["", "## Türkçe", "",
              f"- [Proje sayfası]({SITE_URL}tr/): {texts['tr']['description']}",
              f"- [Rehber]({SITE_URL}{doc_url(GUIDE['tr'])}): özellikler, kurulum, kullanım "
              "(Türkçe kullanıcı rehberi)",
              "", "## Optional", "",
              f"- [Full documentation in one file]({SITE_URL}llms-full.txt): every English page "
              "of the documentation, in the order of its navigation, each with its address",
              f"- [Source code]({GITHUB}): the repository on GitHub",
              f"- [Changelog]({GITHUB}/blob/main/CHANGELOG.md): every release's changes",
              "- [PyPI](https://pypi.org/project/ser2netweb/): the Python package",
              f"- [Security policy]({GITHUB}/blob/main/SECURITY.md): reporting vulnerabilities",
              f"- [Commercial license]({GITHUB}/blob/main/COMMERCIAL_LICENSE.md): for "
              "closed-source products, devices and SaaS", ""]
    return "\n".join(lines)


def sitemap_urls(site: str) -> list[str]:
    """The page addresses of SITE's sitemaps (the index, then each of its sitemaps that is
    in SITE)."""
    def locs(path: str) -> list[str]:
        with open(os.path.join(site, path), encoding="utf-8") as fh:
            return re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", fh.read())
    urls = []
    for child in locs("sitemap.xml"):
        rel = html.unescape(child)[len(SITE_URL):] if child.startswith(SITE_URL) else ""
        if rel and os.path.isfile(os.path.join(site, rel)):
            urls += [html.unescape(u) for u in locs(rel)]
    return list(dict.fromkeys(u for u in urls if u.startswith(SITE_URL)))


def page_file(site: str, url: str) -> str:
    rel = urllib.parse.unquote(url[len(SITE_URL):])
    return os.path.join(site, rel + "index.html" if rel.endswith("/") or not rel else rel)


def changed(site: str, fetch=None) -> list[str]:
    """The pages of SITE's sitemaps whose file differs from the one the site serves now
    (one that can't be fetched counts as changed): before a deployment, what it changes."""
    def get(url: str) -> bytes | None:
        # (the sitemaps' addresses: SITE_URL's, https only)
        req = urllib.request.Request(url, headers={"User-Agent": "ser2netweb-site-build"})  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
                return resp.read()
        except (OSError, ValueError):
            return None
    fetch = fetch or get
    out = []
    for url in sitemap_urls(site):
        path = page_file(site, url)
        if not os.path.isfile(path):
            continue
        with open(path, "rb") as fh:
            if fetch(url) != fh.read():
                out.append(url)
    return out


def indexnow(urls: list[str], key: str, post=None) -> int:
    """POST URLS to the IndexNow API (Bing and the other engines that share it), with the key
    the site publishes at its root; the HTTP status (200 and 202: accepted)."""
    if not urls:
        print("IndexNow: no page changed")
        return 200
    host = urllib.parse.urlsplit(SITE_URL).netloc
    body = json.dumps({"host": host, "key": key, "keyLocation": f"{SITE_URL}{key}.txt",
                       "urlList": urls[:10000]}).encode()

    def send(data: bytes) -> int:
        req = urllib.request.Request(INDEXNOW, data=data, method="POST", headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "ser2netweb-site-build"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 (a fixed https:// URL)
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code
    status = (post or send)(body)
    print(f"IndexNow: {len(urls)} page(s) sent, HTTP {status}")
    return status


def not_found(texts: dict) -> str:
    """404.html: GitHub Pages serves it for any missing path, so its links are absolute."""
    parts = []
    for lang in LANGUAGES:
        t = texts[lang]
        home = BASE_PATH + ("" if lang == "en" else "tr/")
        parts.append(f'<section lang="{lang}"><h1>{esc(t["not_found_title"])}</h1>'
                     f'<p>{esc(t["not_found_text"])} <a href="{home}">{esc(t["not_found_home"])}'
                     f'</a> · <a href="{BASE_PATH}{"docs/" if lang == "en" else "docs/tr/"}">'
                     f'{esc(t["nav_docs"])}</a></p></section>')
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'self'; img-src 'self'">
<meta name="robots" content="noindex">
<title>{esc(texts["en"]["not_found_title"])} · ser2netweb</title>
<link rel="icon" href="{BASE_PATH}assets/icon.png">
<link rel="stylesheet" href="{BASE_PATH}assets/site.css">
</head>
<body>
<main class="narrow">
{"".join(parts)}
</main>
</body>
</html>
"""


def screenshot_name(lang: str) -> str:
    return "dashboard.png" if lang == "en" else "dashboard-tr.png"


# what the landing pages are made of: their <lastmod> is the last commit that changed one
LANDING_SOURCES = ("website/page.html", "website/text.json", "website/site.json",
                   "website/assets")


def landing_date(version: str, root: str = ROOT) -> str | None:
    """The date (YYYY-MM-DD) the landing pages last changed: the newest of the last commit
    to their sources and the release they show (its tag v<version>, when the clone has it);
    None without git or in a shallow clone (whose one commit would date every file)."""
    git = shutil.which("git")
    if not git:
        return None

    def run(*args: str) -> str:
        return subprocess.run([git, *args], cwd=root, capture_output=True, text=True,
                              check=True).stdout.strip()
    try:
        if run("rev-parse", "--is-shallow-repository") != "false":
            return None
        dates = [run("log", "-1", "--format=%cs", "--", *LANDING_SOURCES)]
        tag = subprocess.run([git, "log", "-1", "--format=%cs", f"v{version}", "--"], cwd=root,
                             capture_output=True, text=True)
        if tag.returncode == 0:
            dates.append(tag.stdout.strip())
    except (OSError, subprocess.CalledProcessError):
        return None
    dates = [d for d in dates if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)]
    return max(dates) if dates else None


def sitemap(pages: list[str], lastmod: dict[str, str] | None = None) -> tuple[str, str]:
    """sitemap.xml (the index) and sitemap-pages.xml: PAGES, with the <lastmod> of those
    LASTMOD dates."""
    lastmod = lastmod or {}
    urls = "".join(f"<url><loc>{esc(SITE_URL + p)}</loc>"
                   + (f"<lastmod>{lastmod[p]}</lastmod>" if p in lastmod else "")
                   + "</url>\n" for p in pages)
    pages_xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                 '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                 f"{urls}</urlset>\n")
    index = ('<?xml version="1.0" encoding="UTF-8"?>\n'
             '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
             f"<sitemap><loc>{SITE_URL}sitemap-pages.xml</loc></sitemap>\n"
             f"<sitemap><loc>{SITE_URL}docs/sitemap.xml</loc></sitemap>\n"
             "</sitemapindex>\n")
    return index, pages_xml


def write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def build(out: str, version: str, docs: bool = True, mkdocs: list[str] | None = None) -> None:
    m = VERSION.match(version)
    if not m:
        fail(f"{version!r} is not a version X.Y.Z")
    version = m.group(1)
    if os.path.exists(out) and os.listdir(out):
        fail(f"{out} is not empty")
    with open(os.path.join(SOURCE, "text.json"), encoding="utf-8") as fh:
        texts = json.load(fh)
    with open(os.path.join(SOURCE, "page.html"), encoding="utf-8") as fh:
        template = fh.read()
    settings = site_settings()
    assets = os.path.join(out, "assets")
    shutil.copytree(os.path.join(SOURCE, "assets"), assets)
    shutil.copyfile(os.path.join(ROOT, "packaging", "assets", "ser2netweb.png"),
                    os.path.join(assets, "icon.png"))
    shots_dir = os.path.join(assets, "shots")
    os.makedirs(shots_dir, exist_ok=True)
    for lang in LANGUAGES:
        shutil.copyfile(os.path.join(ROOT, SCREENSHOT[lang]),
                        os.path.join(assets, screenshot_name(lang)))
        for shot_id, filename in GALLERY:
            shutil.copyfile(gallery_source(lang, filename),
                            os.path.join(shots_dir, gallery_asset_name(shot_id, lang)))
        page = landing(lang, version, texts, template, settings)
        write(os.path.join(out, "index.html" if lang == "en" else "tr/index.html"), page)
    write(os.path.join(out, "404.html"), not_found(texts))
    write(os.path.join(out, "llms.txt"), llms_txt(texts, version))
    # (IndexNow: the key at the site's root, where the search engines check it)
    write(os.path.join(out, f"{settings['indexnow_key']}.txt"), settings["indexnow_key"])
    date = landing_date(version)
    index, pages = sitemap(["", "tr/", "packages/"], {"": date, "tr/": date} if date else None)
    write(os.path.join(out, "sitemap.xml"), index)
    write(os.path.join(out, "sitemap-pages.xml"), pages)
    if docs:
        env = dict(os.environ, NO_MKDOCS_2_WARNING="1")
        subprocess.run([*(mkdocs or ["mkdocs"]), "build", "--strict", "--config-file",
                        os.path.join(ROOT, "mkdocs.yml"), "--site-dir",
                        os.path.abspath(os.path.join(out, "docs"))],
                       cwd=ROOT, env=env, check=True)
        # every English page in one file, at the site's root (llmstxt.org)
        os.replace(os.path.join(out, "docs", "llms-full.txt"), os.path.join(out, "llms-full.txt"))
        for path in files(os.path.join(out, "docs")):
            if path.endswith(".html") and path != "404.html":
                with open(os.path.join(out, "docs", path), encoding="utf-8") as fh:
                    want = "tr" if path.startswith("tr/") else "en"
                    if f'<html lang="{want}"' not in fh.read(4096):
                        fail(f"docs/{path} is not lang={want}")
    for path in files(out):
        if reserved(path):
            fail(f"the site has {path}, a package repository path")
    check(out, docs=docs, repositories=False)
    print(f"built the site of ser2netweb {version} in {out}"
          + ("" if docs else " (without the documentation)"))


# --- check -------------------------------------------------------------------------------------

# elements whose address the browser loads by itself, with the page (not a link)
RESOURCES = {("script", "src"), ("img", "src"), ("img", "srcset"), ("source", "src"),
             ("source", "srcset"), ("iframe", "src"), ("frame", "src"), ("embed", "src"),
             ("object", "data"), ("video", "src"), ("video", "poster"), ("audio", "src"),
             ("track", "src"), ("input", "src"), ("image", "href"), ("use", "href")}
# <link rel=...> that load (or let the browser connect early); alternate, canonical and the
# like are links
LOADING_RELS = {"stylesheet", "icon", "shortcut", "apple-touch-icon", "preload",
                "modulepreload", "prefetch", "preconnect", "dns-prefetch", "manifest",
                "mask-icon", "prerender"}
CSS_URL = re.compile(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)|@import\s+(['"])([^'"]+)\3""")


class Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: set[str] = set()
        self.refs: list[tuple[str, str, bool]] = []  # (tag, address, loaded by the page)
        self.styles: list[str] = []
        self._in_style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        for name in ("id", "name") if tag == "a" else ("id",):
            if a.get(name):
                self.ids.add(a[name])
        if tag == "a" and "href" in a:
            self.refs.append((tag, a["href"], False))
        if tag == "link" and "href" in a:
            rels = set(a.get("rel", "").lower().split())
            self.refs.append((tag, a["href"], bool(rels & LOADING_RELS)))
        if tag == "meta" and a.get("http-equiv", "").lower() == "refresh":
            url = a.get("content", "").partition("url=")[2] or a.get("content", "").partition("URL=")[2]
            if url:
                self.refs.append((tag, url.strip("'\" "), True))
        for (rtag, attr) in RESOURCES:
            if tag == rtag and a.get(attr):
                for part in (a[attr].split(",") if attr == "srcset" else [a[attr]]):
                    self.refs.append((tag, part.strip().split(" ")[0], True))
        if a.get("style"):
            self.styles.append(a["style"])
        self._in_style = tag == "style"

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self._in_style = False

    def handle_endtag(self, tag: str) -> None:
        self._in_style = False

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self.styles.append(data)


def files(root: str) -> list[str]:
    out = []
    for folder, _dirs, names in os.walk(root):
        for name in names:
            out.append(os.path.relpath(os.path.join(folder, name), root).replace(os.sep, "/"))
    return sorted(out)


def reserved(path: str) -> bool:
    return any(path == p or (p.endswith("/") and path.startswith(p)) for p in REPO_PATHS)


def check(site: str, docs: bool = True, repositories: bool = True) -> None:
    """Every internal link and anchor resolves, nothing is loaded from another site."""
    all_files = set(files(site))
    if not all_files:
        fail(f"{site} is empty")
    pages: dict[str, Page] = {}
    problems: list[str] = []

    def page(path: str) -> Page:
        if path not in pages:
            p = Page()
            with open(os.path.join(site, path), encoding="utf-8") as fh:
                p.feed(fh.read())
            pages[path] = p
        return pages[path]

    def target(base: str, address: str) -> tuple[str | None, str, bool]:
        """(the file in the site or None for another site's, the #anchor, external)"""
        parts = urllib.parse.urlsplit(address)
        if parts.scheme in ("mailto", "tel", "data"):
            return None, "", parts.scheme != "data"
        if parts.scheme in ("http", "https") or address.startswith("//"):
            full = urllib.parse.urlunsplit(("https", parts.netloc, parts.path, "", ""))
            if not full.startswith(SITE_URL) and full + "/" != SITE_URL:
                return None, "", True
            path = full[len(SITE_URL):] if full.startswith(SITE_URL) else ""
        elif parts.scheme:
            return None, "", True
        elif address.startswith("/"):
            if not (parts.path + "/").startswith(BASE_PATH):
                problems.append(f"{base}: {address} is outside {BASE_PATH}")
                return None, "", False
            path = parts.path[len(BASE_PATH):]
        else:
            path = posixpath.join(posixpath.dirname(base), parts.path) if parts.path else base
        path = urllib.parse.unquote(path)
        folder = path in ("", ".") or path.endswith(("/", "/."))
        path = posixpath.normpath(path) if path else "."
        if path == ".":
            path = "index.html"
        elif folder or (path not in all_files and path + "/index.html" in all_files):
            path += "/index.html"
        return path, urllib.parse.unquote(parts.fragment), False

    links = 0
    for path in sorted(all_files):
        if path.endswith(".css"):
            with open(os.path.join(site, path), encoding="utf-8") as fh:
                css = fh.read()
            for m in CSS_URL.finditer(css):
                address = m.group(2) or m.group(4)
                if address.startswith(("data:", "#")):
                    continue
                dest, _, external = target(path, address)
                if external:
                    problems.append(f"{path}: loads {address} from another site")
                elif dest and dest not in all_files:
                    problems.append(f"{path}: {address} is not in the site")
            continue
        if not path.endswith(".html"):
            continue
        if repositories is False and reserved(path):
            continue
        p = page(path)
        for style in p.styles:
            for m in CSS_URL.finditer(style):
                address = m.group(2) or m.group(4)
                if not address.startswith("data:") and target(path, address)[2]:
                    problems.append(f"{path}: a style loads {address} from another site")
        for tag, address, loaded in p.refs:
            address = address.strip()
            if not address or address.startswith("javascript:"):
                continue
            dest, anchor, external = target(path, address)
            if external:
                if loaded:
                    problems.append(f"{path}: <{tag}> loads {address} from another site")
                continue
            if dest is None:
                continue
            links += 1
            if not docs and dest.startswith("docs/"):
                continue
            if not repositories and reserved(dest):
                continue
            if dest not in all_files:
                problems.append(f"{path}: {address} -> {dest} is not in the site")
                continue
            if anchor and dest.endswith(".html") and anchor not in page(dest).ids:
                problems.append(f"{path}: {address}: no #{anchor} in {dest}")
    if problems:
        fail(f"{len(problems)} problem(s) in {site}:\n  " + "\n  ".join(sorted(set(problems))))
    print(f"checked {site}: {sum(1 for f in all_files if f.endswith('.html'))} pages, "
          f"{links} internal links and anchors resolve, nothing loaded from another site")


# --- merge -------------------------------------------------------------------------------------

def digest(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def merge(web: str, site: str, docs: bool = True) -> None:
    web_files, site_files = files(web), files(site)
    if not web_files:
        fail(f"{web} is empty")
    for need in ("deb/dists/stable/InRelease", "deb/dists/stable/Release",
                 "deb/dists/stable/Release.gpg", "ser2netweb.sources", "ser2netweb.repo",
                 f"{pr.KEYRING}.gpg", f"{pr.KEYRING}.asc", "packages/index.html",
                 *(f"rpm/{arch}/repodata/repomd.xml{ext}" for arch in pr.RPM_ARCHES
                   for ext in ("", ".asc"))):
        if need not in site_files:
            fail(f"{site} is not a package repository tree: no {need}")
    before = {f: digest(os.path.join(site, f)) for f in site_files}
    existing = set(site_files) | {f.rsplit("/", i)[0] for f in site_files
                                  for i in range(1, f.count("/") + 1)}
    for path in web_files:
        if reserved(path):
            fail(f"{web} has {path}, a package repository path")
        if path in existing or any(path.startswith(f + "/") for f in site_files):
            fail(f"{path} of {web} is in {site} already")
    for path in web_files:
        dest = os.path.join(site, path)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(os.path.join(web, path), dest)
    changed = [f for f, h in before.items()
               if not os.path.isfile(os.path.join(site, f)) or digest(os.path.join(site, f)) != h]
    if changed:
        fail("the merge changed repository files: " + ", ".join(changed))
    print(f"merged {len(web_files)} files of {web} into {site}; its {len(site_files)} "
          "package repository files are unchanged")
    check(site, docs=docs)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("out")
    b.add_argument("--version", default="")
    b.add_argument("--no-docs", action="store_true")
    b.add_argument("--mkdocs", default="mkdocs", help="the mkdocs command (default: mkdocs)")
    c = sub.add_parser("check")
    c.add_argument("site")
    c.add_argument("--no-docs", action="store_true")
    m = sub.add_parser("merge")
    m.add_argument("web")
    m.add_argument("site")
    ch = sub.add_parser("changed")
    ch.add_argument("site")
    n = sub.add_parser("indexnow")
    n.add_argument("urls")
    args = ap.parse_args(argv)
    if args.cmd == "build":
        build(args.out, args.version or default_version(), docs=not args.no_docs,
              mkdocs=args.mkdocs.split())
    elif args.cmd == "check":
        check(args.site, docs=not args.no_docs,
              repositories=os.path.exists(os.path.join(args.site, "packages", "index.html")))
    elif args.cmd == "changed":
        for url in changed(args.site):
            print(url)
    elif args.cmd == "indexnow":
        with open(args.urls, encoding="utf-8") as fh:
            urls = [line.strip() for line in fh if line.strip().startswith(SITE_URL)]
        status = indexnow(urls, site_settings()["indexnow_key"])
        return 0 if status in (200, 202) else 1
    else:
        merge(args.web, args.site)
    return 0


if __name__ == "__main__":
    sys.exit(main())
