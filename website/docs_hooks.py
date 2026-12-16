"""MkDocs hooks of the documentation site (mkdocs.yml, built by tools/build/build_site.py).

The guides in docs/ are written for GitHub, where a link may point anywhere in the
repository (../packaging/..., ../README.en.md, ../../SECURITY.md). On the site such a link
goes to the file on GitHub; links between the guides stay on the site, where MkDocs checks
them and their anchors (strict: a broken one fails the build). The two start pages,
/docs/ and /docs/tr/, are made here from the list below rather than kept as files, and the
icon comes from packaging/, so docs/ holds nothing for the site alone. The pages under
tr/ are marked lang="tr".
"""
from __future__ import annotations

import os
import posixpath
import re

from mkdocs.structure.files import File, Files

REPOSITORY = "https://github.com/haliskilic/ser2netweb"
HOME = "https://haliskilic.github.io/ser2netweb/"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# (file, English title, English description); the Turkish start page lists the Turkish
# guide first, then the English pages with the same titles
GUIDES = (
    ("GUIDE.md", "Guide", "Everything: features, installing on every platform, the web UI, "
                          "the REST API, the cluster, security, updates, history"),
    ("CAN.md", "CAN buses", "USB-CAN adapters shared over the network, the client, bench results"),
    ("DOCKER.md", "Docker", "The image, compose, devices, ports, data and upgrades"),
    ("WINDOWS.md", "Windows", "The exe, the service, winget / Scoop / Chocolatey, the firewall"),
    ("PACKAGES.md", "Linux package repositories", "The signed APT and DNF / zypper repositories"),
    ("LINUX-SERIAL.md", "Serial ports on Linux", "Access rights, stable names, troubleshooting"),
    ("VIRTUAL-COM.md", "Virtual COM ports", "A local COM / tty port for a remote serial port"),
    ("MIGRATING-FROM-SER2NET.md", "Moving from ser2net", "Importing ser2net.yaml / ser2net.conf"),
    ("MODBUS-MQTT.md", "MQTT, Modbus, Sparkplug B", "What is published and accepted, point by point"),
    ("SSO.md", "LDAP / AD and OIDC sign-in", "Single sign-on against a directory or an OIDC provider"),
    ("REVERSE-PROXY.md", "Reverse proxy", "nginx, Apache, Caddy, Traefik and IIS in front of the UI"),
    ("MONITORING.md", "Monitoring & Syslog", "Prometheus scrape/alert rules, Grafana dashboard, and RFC 5424 Syslog streaming"),
    ("PRIVACY.md", "Personal data", "What is stored, what leaves the host (English and Turkish)"),
    ("maintainers/PACKAGING.md", "Packaging", "For distribution packagers"),
    ("maintainers/SIGNING.md", "Code signing", "Signing the Windows executable"),
)

EN_START = """\
# ser2netweb documentation

Serial ports and CAN buses on the network, managed from a web page.
[Project page]({home}) · [Releases]({repo}/releases) · [Source code]({repo}) ·
[Türkçe](tr/index.md)

{items}
"""

TR_START = """\
# ser2netweb belgeleri

Seri portlar ve CAN hatları ağda, bir web sayfasından yönetilir.
[Proje sayfası]({home}tr/) · [Sürümler]({repo}/releases) · [Kaynak kod]({repo}) ·
[English](../index.md)

- **[Rehber](REHBER.md)**: özellikler, her platformda kurulum, web arayüzü, REST API, cluster,
  güvenlik, güncellemeler, geçmiş (Türkçe)

Diğer sayfalar İngilizcedir:

{items}
"""

# ](target) and ](<target>) of inline links and images
LINK = re.compile(r"(\]\()(<[^>\n]*>|[^)\s]+)")
SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _items(prefix: str) -> str:
    return "\n".join(f"- **[{title}]({prefix}{name})**: {text}" for name, title, text in GUIDES)


def on_files(files: Files, config) -> Files:
    for uri, content in (
            ("index.md", EN_START.format(home=HOME, repo=REPOSITORY, items=_items(""))),
            ("tr/index.md", TR_START.format(home=HOME, repo=REPOSITORY, items=_items("../")))):
        files.append(File.generated(config, uri, content=content))
    files.append(File.generated(config, "assets/icon.png",
                                abs_src_path=os.path.join(ROOT, "packaging", "assets", "ser2netweb.png")))
    return files


def github_link(target: str, page_uri: str) -> str | None:
    """The GitHub address of a relative link that leaves docs/, else None."""
    if not target or target.startswith(("#", "/")) or SCHEME.match(target):
        return None
    path, sep, anchor = target.partition("#")
    joined = posixpath.normpath(posixpath.join("docs", posixpath.dirname(page_uri), path))
    if joined == "docs" or joined.startswith("docs/") or joined.startswith(".."):
        return None
    kind = "tree" if os.path.isdir(os.path.join(ROOT, joined)) else "blob"
    return f"{REPOSITORY}/{kind}/main/{joined}{sep}{anchor}"


def on_post_page(output: str, page, config) -> str:
    """The Turkish pages (tr/) as lang="tr": the theme writes the site's language, en."""
    if page.file.src_uri.startswith("tr/"):
        output = output.replace('<html lang="en"', '<html lang="tr"', 1)
    return output


def on_page_markdown(markdown: str, page, config, files) -> str:
    def swap(m: re.Match) -> str:
        target = m.group(2)
        bare = target[1:-1] if target.startswith("<") else target
        url = github_link(bare, page.file.src_uri)
        return m.group(0) if url is None else f"{m.group(1)}{url}"

    out, fenced = [], False
    for line in markdown.splitlines(keepends=True):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        out.append(line if fenced else LINK.sub(swap, line))
    return "".join(out)
