"""The project website on GitHub Pages, https://haliskilic.github.io/ser2netweb/.

    python3 tools/build_site.py build OUT [--version X.Y.Z] [--no-docs] [--mkdocs CMD]
        the landing page from website/ (OUT/index.html in English, OUT/tr/index.html in
        Turkish, OUT/404.html, OUT/assets/), the documentation site (mkdocs.yml: `mkdocs
        build` into OUT/docs/, the guides in docs/ and docs/tr/, with a Markdown copy of every
        page at its source's path and OUT/llms-full.txt: website/docs_hooks.py) and
        sitemap.xml, then `check`. VERSION (default: ser2netweb/__init__.py's) is the latest release the page
        shows, with its release notes, image tags and downloads. --no-docs leaves the
        documentation out (and its links unchecked): tests without MkDocs.
    python3 tools/build_site.py check SITE [--no-docs]
        every link, image, script and stylesheet between the pages of SITE resolves to a file
        of SITE, every #anchor to an id of its page (no network: links to other sites are
        not followed), and no page or stylesheet loads anything from another site (no
        fonts, scripts, images or frames from elsewhere: the site makes no third-party
        requests).
    python3 tools/build_site.py merge WEB SITE
        WEB (a `build` output) copied into SITE, the package repository tree
        tools/package_repo.py built and signed: no file of WEB may exist in SITE or have a
        package repository path (deb/, rpm/, packages/, ser2netweb.sources,
        ser2netweb.repo, the keyring), and every file of SITE is the same afterwards
        (SHA-256 before and after). Then `check` on the whole tree.

.github/workflows/package-repo.yml publishes the merged tree: the landing page, /docs/ and,
at the paths installed systems use, the APT and DNF / zypper repositories, with their
instructions at /packages/ (tools/package_repo.py). ci.yml builds and checks the site on
every pull request. MkDocs and Material for MkDocs are CI-only tools, pinned with their
hashes in requirements-docs.txt; the landing page itself needs the standard library only.
"""
from __future__ import annotations

import argparse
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
import urllib.parse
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
# the paths of the package repositories (tools/package_repo.py build and sign): systems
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


def fail(message: str) -> NoReturn:
    print(f"FAIL: {message}", file=sys.stderr)
    raise SystemExit(1)


def default_version() -> str:
    with open(os.path.join(ROOT, "ser2netweb", "__init__.py"), encoding="utf-8") as fh:
        m = re.search(r'^__version__ = "([^"]+)"', fh.read(), re.M)
    if not m:
        fail("no __version__ in ser2netweb/__init__.py")
    return m.group(1)


def guide_redirects() -> dict[str, dict[str, str]]:
    with open(REDIRECTS, encoding="utf-8") as fh:
        return {k: v for k, v in json.load(fh).items() if k.endswith(".md")}


def doc_url(target: str) -> str:
    """docs/ file (with #anchor) -> its address on the documentation site (MkDocs'
    directory URLs: CAN.md -> docs/CAN/, guide/index.md -> docs/guide/), relative to the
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


# --- the install channels -------------------------------------------------------------------

def channels(version: str) -> list[dict]:
    """The install tabs: label, the commands (as docs/ and the READMEs give them; the APT
    and DNF / zypper ones from tools/package_repo.py, which the container tests run) and
    the guide's section, by language."""
    tag = f"v{version}"
    download = f"{GITHUB}/releases/download/{tag}"
    enable = "sudo systemctl enable --now ser2netweb"
    return [
        {"id": "winget", "label": "winget",
         "commands": ["winget install haliskilic.ser2netweb"],
         "doc": {"en": "GUIDE.md#windows-package-managers-winget-scoop-chocolatey",
                 "tr": "tr/REHBER.md#windows-paket-yöneticileri-winget-scoop-chocolatey"}},
        {"id": "scoop", "label": "Scoop",
         "commands": ["scoop bucket add haliskilic https://github.com/haliskilic/scoop-bucket",
                      "scoop install haliskilic/ser2netweb"],
         "doc": {"en": "GUIDE.md#windows-package-managers-winget-scoop-chocolatey",
                 "tr": "tr/REHBER.md#windows-paket-yöneticileri-winget-scoop-chocolatey"}},
        {"id": "choco", "label": "Chocolatey",
         "commands": ["choco install ser2netweb"],
         "doc": {"en": "GUIDE.md#windows-package-managers-winget-scoop-chocolatey",
                 "tr": "tr/REHBER.md#windows-paket-yöneticileri-winget-scoop-chocolatey"}},
        {"id": "apt", "label": "APT", "fingerprint": True, "packages": True,
         "commands": [*pr.commands("apt"), enable],
         "doc": {"en": "GUIDE.md#package-repositories-apt-dnf-zypper",
                 "tr": "tr/REHBER.md#paket-depoları-apt-dnf-zypper"}},
        {"id": "dnf", "label": "DNF / zypper", "fingerprint": True, "packages": True,
         # (one block each: a copy gives one system's commands)
         "blocks": [("Fedora, RHEL, AlmaLinux, Rocky", [*pr.commands("dnf"), enable]),
                    ("openSUSE", [*pr.commands("zypper"), enable])],
         "doc": {"en": "GUIDE.md#package-repositories-apt-dnf-zypper",
                 "tr": "tr/REHBER.md#paket-depoları-apt-dnf-zypper"}},
        {"id": "brew", "label": "Homebrew",
         "commands": ["brew trust haliskilic/tap", "brew install haliskilic/tap/ser2netweb",
                      "brew services start ser2netweb"],
         "doc": {"en": "GUIDE.md#homebrew-macos-linux", "tr": "tr/REHBER.md#homebrew-macos-linux"}},
        {"id": "aur", "label": "AUR",
         "commands": ["yay -S ser2netweb-bin", enable],
         "doc": {"en": "GUIDE.md#arch-linux-aur", "tr": "tr/REHBER.md#arch-linux-aur"}},
        {"id": "snap", "label": "Snap",
         "commands": ["sudo snap install ser2netweb",
                      "sudo snap connect ser2netweb:raw-usb",
                      "sudo snap start --enable ser2netweb.daemon"],
         "doc": {"en": "GUIDE.md#snap", "tr": "tr/REHBER.md#snap"}},
        {"id": "docker", "label": "Docker",
         "commands": [
             "docker run -d --name ser2netweb --restart unless-stopped --init --stop-timeout 180 \\",
             "  -p 8080:8080 -p 4001:4001 \\",
             "  --device /dev/serial/by-id/usb-FTDI_...-if00-port0:/dev/ttyUSB0 \\",
             "  --log-opt max-size=10m --log-opt max-file=3 \\",
             "  -v ser2net-data:/data \\",
             f"  ghcr.io/haliskilic/ser2netweb:{version}"],
         "doc": {"en": "DOCKER.md", "tr": "tr/REHBER.md#docker"}},
        {"id": "pip", "label": "pipx / pip",
         "commands": ["pipx install ser2netweb"],
         "doc": {"en": "GUIDE.md#pipx--pip", "tr": "tr/REHBER.md#pipx--pip"}},
        {"id": "binary", "label": "Binaries", "label_tr": "Binary",
         "downloads": {
             "windows": [("ser2netweb-windows-x64.exe", f"{download}/ser2netweb-windows-x64.exe")],
             "linux": [(name, f"{download}/{name}") for name in (
                 "ser2netweb-linux-x64", "ser2netweb-linux-arm64",
                 "ser2netweb-standalone.service", "ser2netweb-install.sh", "SHA256SUMS")]},
         "commands_windows": ["ser2netweb-windows-x64.exe --install-service"],
         "commands": ["sudo sh ser2netweb-install.sh"],
         "doc": {"en": "GUIDE.md#standalone-binary-nothing-else-to-install",
                 "tr": "tr/REHBER.md#standalone-binary-başka-hiçbir-şey-kurmak-gerekmez"}},
    ]


def blocks(ch: dict) -> list[tuple[str, list[str]]]:
    """A channel's command blocks: (label, lines), the label empty for a channel's only one."""
    return ch.get("blocks") or [("", ch["commands"])]


# --- the landing page -------------------------------------------------------------------------

def esc(text: str) -> str:
    return html.escape(text, quote=True)


def code_block(lines: list[str], t: dict) -> str:
    text = "\n".join(lines)
    return (f'<div class="code"><pre><code>{esc(text)}</code></pre>'
            f'<button type="button" class="copy" data-copied="{esc(t["copied"])}">'
            f'{esc(t["copy"])}</button></div>')


def install_tabs(t: dict, lang: str, version: str, up: str) -> str:
    tabs, panels = [], []
    fingerprint = pr.spaced(pr.FINGERPRINT)
    for i, ch in enumerate(channels(version)):
        cid = ch["id"]
        label = ch.get(f"label_{lang}", ch["label"])
        selected = "true" if i == 0 else "false"
        tabs.append(f'<button type="button" role="tab" id="tab-{cid}" aria-controls="panel-{cid}" '
                    f'aria-selected="{selected}">{esc(label)}</button>')
        note = esc(t["channel_notes"][cid])
        if ch.get("fingerprint"):
            note += f' <code class="fpr">{esc(fingerprint)}</code>'
        body = [f'<h3 class="panel-title">{esc(label)}</h3>', f"<p>{note}</p>"]
        if "downloads" in ch:
            body.append(f'<p><strong>{esc(t["binary_windows"])}:</strong> ' + ", ".join(
                f'<a href="{esc(url)}">{esc(name)}</a>' for name, url in ch["downloads"]["windows"])
                + "</p>")
            body.append(code_block(ch["commands_windows"], t))
            body.append(f'<p>{esc(t["binary_linux"])}:</p>')
            body.append("<p>" + " · ".join(f'<a href="{esc(url)}">{esc(name)}</a>'
                                           for name, url in ch["downloads"]["linux"]) + "</p>")
        for label, lines in blocks(ch):
            if label:
                body.append(f'<p class="block-label">{esc(label)}</p>')
            body.append(code_block(lines, t))
        more = [f'<a href="{up}{esc(doc_url(ch["doc"][lang]))}">{esc(t["more"])}</a>']
        if ch.get("packages"):
            more.append(f'<a href="{up}packages/">{esc(t["repo_page"])}</a>')
        if "downloads" in ch:
            more.append(f'<a href="{GITHUB}/releases/tag/v{esc(version)}">{esc(t["binary_all"])}</a>')
        body.append('<p class="more">' + " · ".join(more) + "</p>")
        panels.append(f'<section class="panel" role="tabpanel" id="panel-{cid}" '
                      f'aria-labelledby="tab-{cid}">' + "\n".join(body) + "</section>")
    return ('<div class="tabs" data-tabs>\n<div class="tablist" role="tablist">'
            + "".join(tabs) + "</div>\n" + "\n".join(panels) + "\n</div>")


def features(t: dict, up: str) -> str:
    cards = []
    for title, text, target in t["features"]:
        cards.append(f'<article class="card"><h3>{esc(title)}</h3><p>{esc(text)}</p>'
                     f'<a href="{up}{esc(doc_url(target))}">{esc(t["details"])}</a></article>')
    return '<div class="cards">' + "\n".join(cards) + "</div>"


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


def architecture(t: dict) -> str:
    stages = []
    for i, (title, items) in enumerate(t["arch_stages"], 1):
        lis = "".join(f"<li>{esc(item)}</li>" for item in items)
        stages.append(
            f'<li class="arch-stage"><span class="arch-step">0{i}</span>'
            f"<h3>{esc(title)}</h3><ul>{lis}</ul></li>"
        )
    return '<ol class="arch">' + "\n".join(stages) + "</ol>"


def screenshots_html(t: dict, lang: str, up: str) -> str:
    by_id = dict(GALLERY)
    items = []
    for shot_id, title, caption, alt in t["screenshots"]:
        if shot_id not in by_id:
            fail(f"website/text.json: unknown screenshot id {shot_id!r}")
        src_path = gallery_source(lang, by_id[shot_id])
        w, h = png_size(src_path)
        href = f'{up}assets/shots/{gallery_asset_name(shot_id, lang)}'
        items.append(
            f'<figure class="gallery-item">'
            f'<a class="gallery-link" href="{esc(href)}" data-title="{esc(title)}" '
            f'data-caption="{esc(caption)}">'
            f'<img src="{esc(href)}" width="{w}" height="{h}" loading="lazy" decoding="async" '
            f'alt="{esc(alt)}"></a>'
            f'<figcaption><strong>{esc(title)}</strong><span>{esc(caption)}</span></figcaption>'
            f"</figure>"
        )
    return '<div class="gallery">' + "\n".join(items) + "</div>"


def json_ld(t: dict, version: str, url: str) -> str:
    data = {
        "@context": "https://schema.org", "@type": "SoftwareApplication",
        "name": "ser2netweb", "url": url, "description": t["description"],
        "applicationCategory": "UtilitiesApplication",
        "operatingSystem": "Windows, Linux, macOS", "softwareVersion": version,
        "license": "https://www.gnu.org/licenses/agpl-3.0.html",
        "downloadUrl": f"{GITHUB}/releases/tag/v{version}", "codeRepository": GITHUB,
        "inLanguage": t["lang"], "image": SITE_URL + "assets/social.png",
        "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
    }
    # (</ can't end the script element early: json.dumps escapes no "/", so do it here)
    return json.dumps(data, ensure_ascii=False, indent=1).replace("</", "<\\/")


def render(template: str, values: dict[str, str]) -> str:
    def value(m: re.Match) -> str:
        if m.group(1) not in values:
            fail(f"website/page.html: no value for {{{{{m.group(1)}}}}}")
        return values[m.group(1)]
    return re.sub(r"\{\{(\w+)\}\}", value, template)


def landing(lang: str, version: str, texts: dict, template: str) -> str:
    t = texts[lang]
    other = "tr" if lang == "en" else "en"
    up = "" if lang == "en" else "../"
    url = SITE_URL if lang == "en" else SITE_URL + "tr/"
    guide = GUIDE[lang]
    values = {
        "lang": lang, "title": esc(t["title"]), "description": esc(t["description"]),
        "url": url, "url_en": SITE_URL, "url_tr": SITE_URL + "tr/",
        "locale": t["locale"], "locale_other": texts[other]["locale"],
        "social": SITE_URL + "assets/social.png", "up": up, "home": up or "./",
        "json_ld": json_ld(t, version, url),
        "skip": esc(t["skip"]), "nav_features": esc(t["nav_features"]),
        "nav_screenshots": esc(t["nav_screenshots"]),
        "nav_install": esc(t["nav_install"]), "nav_docs": esc(t["nav_docs"]),
        "nav_github": esc(t["nav_github"]), "github": GITHUB,
        "docs": up + ("docs/" if lang == "en" else "docs/tr/"),
        "other_href": "tr/" if lang == "en" else "../", "other_lang": other,
        "other_language": esc(t["other_language"]), "theme_button": esc(t["theme_button"]),
        "theme_auto": esc(t["theme_auto"]), "theme_light": esc(t["theme_light"]),
        "theme_dark": esc(t["theme_dark"]),
        "headline": esc(t["headline"]), "lead": esc(t["lead"]),
        "cta_install": esc(t["cta_install"]), "cta_docs": esc(t["cta_docs"]),
        "cta_github": esc(t["cta_github"]), "latest": esc(t["latest"]),
        "version": esc(version), "release_url": f"{GITHUB}/releases/tag/v{esc(version)}",
        "release_notes": esc(t["release_notes"]),
        "screenshot": up + "assets/" + os.path.basename(screenshot_name(lang)),
        "screenshot_w": str(SCREENSHOT_SIZE[0]), "screenshot_h": str(SCREENSHOT_SIZE[1]),
        "screenshot_alt": esc(t["screenshot_alt"]), "independent": esc(t["independent"]),
        "features_title": esc(t["features_title"]), "features": features(t, up),
        "arch_title": esc(t["arch_title"]), "arch_intro": esc(t["arch_intro"]),
        "architecture": architecture(t),
        "screenshots_title": esc(t["screenshots_title"]),
        "screenshots_intro": esc(t["screenshots_intro"]),
        "screenshots": screenshots_html(t, lang, up),
        "lightbox_label": esc(t["lightbox_label"]),
        "lightbox_close": esc(t["lightbox_close"]),
        "install_title": esc(t["install_title"]), "install_intro": esc(t["install_intro"]),
        "install_intro_href": up + esc(doc_url(guide + ("#install--run" if lang == "en"
                                                         else "#kurulum--çalıştırma"))),
        "install_intro_link": esc(t["install_intro_link"]),
        "install_tabs": install_tabs(t, lang, version, up),
        "start_title": esc(t["start_title"]), "start_text": esc(t["start_text"]),
        "start_href": up + esc(doc_url(guide + ("#usage" if lang == "en" else "#kullanım"))),
        "start_link": esc(t["start_link"]),
        "license_title": esc(t["license_title"]), "license_text": esc(t["license_text"]),
        "license_href": up + esc(doc_url(guide + ("#license" if lang == "en" else "#lisans"))),
        "license_link": esc(t["license_link"]),
        "commercial_href": f"{GITHUB}/blob/main/COMMERCIAL_LICENSE.md",
        "commercial_link": esc(t["commercial_link"]),
        "sponsor_link": esc(t["sponsor_link"]),
        "footer_privacy": esc(t["footer_privacy"]),
        "footer_packages": esc(t["footer_packages"]),
        "footer_privacy_doc": esc(t["footer_privacy_doc"]),
        "privacy_href": up + "docs/PRIVACY/",
    }
    return render(template, values)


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


def sitemap(pages: list[str]) -> tuple[str, str]:
    urls = "".join(f"<url><loc>{esc(SITE_URL + p)}</loc></url>\n" for p in pages)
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
        page = landing(lang, version, texts, template)
        write(os.path.join(out, "index.html" if lang == "en" else "tr/index.html"), page)
    write(os.path.join(out, "404.html"), not_found(texts))
    index, pages = sitemap(["", "tr/", "packages/"])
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
    args = ap.parse_args(argv)
    if args.cmd == "build":
        build(args.out, args.version or default_version(), docs=not args.no_docs,
              mkdocs=args.mkdocs.split())
    elif args.cmd == "check":
        check(args.site, docs=not args.no_docs,
              repositories=os.path.exists(os.path.join(args.site, "packages", "index.html")))
    else:
        merge(args.web, args.site)
    return 0


if __name__ == "__main__":
    sys.exit(main())
