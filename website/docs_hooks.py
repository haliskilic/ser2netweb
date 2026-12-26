"""MkDocs hooks of the documentation site (mkdocs.yml, built by tools/build/build_site.py).

The guides in docs/ are written for GitHub, where a link may point anywhere in the
repository (../packaging/..., ../README.md, ../../SECURITY.md). On the site such a link
goes to the file on GitHub; links between the guides stay on the site, where MkDocs checks
them and their anchors (strict: a broken one fails the build). The two start pages,
/docs/ and /docs/tr/, are made here from the groups of pages below (GROUPS: by what the
reader wants to do, the navigation's groups too) rather than kept as files, and the icon
comes from packaging/, so docs/ holds nothing for the site alone. Every English page has a
Turkish twin under tr/ (TWINS; the build fails without one): the Turkish start page and the
navigation's Turkish section list the twins only, and the pages under tr/ are lang="tr".

The user guide is a set of topic pages (docs/user-guide/, docs/tr/kilavuz/). The one-page guides
they came from, docs/GUIDE.md and docs/tr/REHBER.md, stay as index pages with every old
heading (so its id) and a link to the section's new place; on the site they are noindex, out
of the search and the sitemap, and a first-party script (assets/guide-redirect.js, made here
from website/guide-redirects.json) sends /docs/GUIDE/#anchor on to that place at once (also
the anchors of headings renamed before 3.9.0). Every heading id of those two pages must be a
key of the map: the build fails otherwise. docs/PRIVACY.md held both languages up to 3.10.0:
the same script sends its Turkish half's old anchors (/docs/PRIVACY/#türkçe, SPLIT) on to
its Turkish twin.

For scripts and AI assistants every page is also served as Markdown at the path of its source
in docs/ (/docs/user-guide/install/ -> /docs/user-guide/install.md, /docs/user-guide/ ->
/docs/user-guide/index.md; the start pages say so), and llms-full.txt holds every English page in
the order of the navigation, each under its title with its address (tools/build/build_site.py
moves it to the site's root). Every page and its Turkish twin name each other with hreflang
in the sitemap, not in the page: the theme's script fetches a sitemap.xml next to every
<link rel="alternate"> a page has. The sitemap's <lastmod> is the date of the page's
last commit (none in a shallow clone, where every file would get the same date); images get
their size and, below the top of the page, loading="lazy".
"""
from __future__ import annotations

import gzip
import json
import os
import posixpath
import re
import shutil
import struct
import subprocess

from mkdocs.exceptions import PluginError
from mkdocs.structure.files import File, Files

REPOSITORY = "https://github.com/haliskilic/ser2netweb"
HOME = "https://haliskilic.github.io/ser2netweb/"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REDIRECTS = os.path.join(ROOT, "website", "guide-redirects.json")
REDIRECT_JS = "assets/guide-redirect.js"
# the theme's additions (mkdocs.yml extra_css): contrast of code comments, underlined links
DOCS_CSS = "assets/docs.css"
# the search dialog's accessible name (the theme gives it none), by the page's language
SEARCH_DIALOG = '<div class="md-search" data-md-component="search" role="dialog"'
SEARCH_LABEL = {"en": "Search", "tr": "Arama"}
LLMS_FULL = "llms-full.txt"
# the one-page guides, kept as index pages of their old headings: their language
STUBS = {"GUIDE.md": "en", "tr/REHBER.md": "tr"}
# English folder -> Turkish folder: each page has its Turkish twin there under the same name
# (the topic guides of docs/ itself and the start page in tr/; tests/packaging/test_docs.py
# checks that each pair has the same structure)
TWINS = (("user-guide/", "tr/kilavuz/"), ("use-cases/", "tr/use-cases/"),
         ("maintainers/", "tr/maintainers/"), ("", "tr/"))
# a page that was in English and Turkish (up to 3.10.0), split into twins: its Turkish half's
# old anchors on the English page's address -> the Turkish page (the half's heading -> the
# page's top, its sections -> the same anchors there)
SPLIT = {"PRIVACY.md": ("türkçe", ("neler-ne-kadar-süre-saklanır", "host-dışına-neler-çıkar",
                                   "daha-az-tutan-ayarlar", "erişim-talepleri", "silme",
                                   "kayıtlarınız-için-verbis-işleme-kaydı"))}
# an image this far into the page's text (characters of HTML) or further loads lazily
EAGER = 4000

# The documentation's pages by what the reader wants to do: the groups of the two start pages
# (/docs/, /docs/tr/), of mkdocs.yml's navigation (its sections English and Türkçe have them in
# the same order and with the same titles: tests/packaging/test_site.py) and of /llms.txt.
# A group: (English heading, Turkish heading, pages); a page: (file, English title, English
# description, Turkish title, Turkish description). Each page has a Turkish twin (TWINS): the
# Turkish start page and navigation list the twins with the Turkish titles, in the same groups
# and order. A topic guide's page sits next to the guide pages it goes deeper into.
GROUPS = (
    ("Get started", "Başlarken", (
        ("user-guide/index.md", "Guide",
         "Start here: the reading path from installing to updates, then every topic of the "
         "guide, one per page",
         "Rehber",
         "Buradan başlayın: kurulumdan güncellemelere okuma sırası, ardından rehberin her "
         "konusu ayrı bir sayfada"),
        ("user-guide/features.md", "Features",
         "Bridges, protocols, the web UI, monitoring, notifications, accounts, AI assistants",
         "Özellikler",
         "Köprüler, protokoller, web arayüzü, izleme, bildirimler, hesaplar, yapay zekâ "
         "asistanları"),
        ("use-cases/index.md", "Use cases",
         "Complete set-ups step by step, from the prerequisites to a check that it works",
         "Kullanım örnekleri",
         "Adım adım eksiksiz kurulumlar, gerekenlerden çalıştığının denetimine kadar"),
        ("use-cases/share-serial-port.md", "Share a USB serial device",
         "A device on a USB-serial adapter becomes a TCP port for other computers",
         "USB seri cihazı paylaşma",
         "USB-seri adaptöre bağlı cihaz, diğer bilgisayarlar için bir TCP portu olur"),
        ("use-cases/rfc2217-virtual-com.md", "RFC 2217 and virtual COM ports",
         "A remote program opens a local COM port or tty; baud rate, parity, RTS and DTR reach "
         "the device",
         "RFC 2217 ve sanal COM portları",
         "Uzak bir program yerel bir COM portu ya da tty açar; baud hızı, parite, RTS ve DTR "
         "cihaza ulaşır"),
        ("use-cases/modbus-gateway-mqtt.md", "Modbus gateway with MQTT",
         "Several masters on one RTU line, polled registers on MQTT or Sparkplug B",
         "MQTT ile Modbus ağ geçidi",
         "Tek RTU hattında birden çok master, sorgulanan register'lar MQTT'de ya da "
         "Sparkplug B'de"),
        ("use-cases/home-assistant.md", "Modbus and serial lines in Home Assistant",
         "Points, units and lines announced by MQTT discovery, with units and limits",
         "Home Assistant'ta Modbus ve seri hatlar",
         "Noktalar, unit'ler ve satırlar MQTT keşfiyle, birimleri ve sınırlarıyla"),
        ("use-cases/console-server.md", "Console server",
         "Serial consoles of switches, routers and boards over telnet and in the browser, with "
         "reset and BREAK",
         "Konsol sunucusu",
         "Switch, router ve kartların seri konsolları telnet ile ve tarayıcıda, sıfırlama ve "
         "BREAK ile"),
        ("use-cases/lab-boards-ai.md", "Lab boards and AI assistants",
         "Boards shared by people, an AI assistant limited to one of them and a nightly test rig",
         "Laboratuvar kartları ve asistanlar",
         "İnsanların, tek karta sınırlı bir yapay zekâ asistanının ve gece testinin paylaştığı "
         "kartlar"),
        ("use-cases/can-over-ethernet.md", "CAN bus over Ethernet",
         "A USB-CAN adapter shared with developers' PCs: browser, client, python-can, socketcand",
         "Ethernet üzerinden CAN",
         "Bir USB-CAN adaptörü geliştiricilerin PC'leriyle paylaşılır: tarayıcı, istemci, "
         "python-can, socketcand"),
        ("user-guide/troubleshooting.md", "Troubleshooting",
         "Short answers to common problems: ports, permissions, the web UI, sign-in, CAN "
         "adapters, updates, logs",
         "Sorun giderme",
         "Sık sorunlara kısa yanıtlar: portlar, izinler, web arayüzü, giriş, CAN adaptörleri, "
         "güncellemeler, günlükler"),
    )),
    ("Install and platforms", "Kurulum ve platformlar", (
        ("user-guide/install.md", "Install & run",
         "Every way to install on Windows, Linux, macOS and Docker, the requirements, the first "
         "start",
         "Kurulum & Çalıştırma",
         "Windows, Linux, macOS ve Docker'a kurmanın her yolu, gereklilikler, ilk başlatma"),
        ("DOCKER.md", "Docker", "The image, compose, devices, ports, data and upgrades",
         "Docker", "İmaj, compose, cihazlar, portlar, veriler ve yükseltmeler"),
        ("WINDOWS.md", "Windows", "The exe, the service, winget / Scoop / Chocolatey, the firewall",
         "Windows", "Exe dosyası, servis, winget / Scoop / Chocolatey, güvenlik duvarı"),
        ("PACKAGES.md", "Linux package repositories",
         "The signed APT and DNF / zypper repositories",
         "Linux paket depoları", "İmzalı APT ve DNF / zypper depoları"),
        ("LINUX-SERIAL.md", "Serial ports on Linux",
         "Access rights, stable names, troubleshooting",
         "Linux seri portları", "Erişim izinleri, kalıcı adlar, sorun giderme"),
        ("user-guide/service.md", "Run as a service",
         "systemd, the Windows service, Docker, ports below 1024",
         "Servis olarak çalıştırma", "systemd, Windows servisi, Docker, 1024 altı portlar"),
        ("MIGRATING-FROM-SER2NET.md", "Moving from ser2net",
         "Importing ser2net.yaml / ser2net.conf",
         "ser2net'ten geçiş", "ser2net.yaml / ser2net.conf içe aktarma"),
    )),
    ("Using it", "Günlük kullanım", (
        ("user-guide/usage.md", "Usage",
         "Mappings in the web UI, the dashboard, Settings, /metrics",
         "Kullanım", "Web arayüzünde eşlemeler, pano, Ayarlar, /metrics"),
        ("user-guide/live-settings.md", "Live and default settings",
         "A change runs at once; Save as default keeps it after a restart",
         "Canlı ve varsayılan ayarlar",
         "Değişiklik hemen çalışır; Varsayılan olarak kaydet onu yeniden başlatmadan sonra da "
         "korur"),
        ("user-guide/console.md", "Console commands",
         "Saved commands, sequences on many mappings, file sending, BREAK and SysRq, DTR / RTS",
         "Konsol komutları",
         "Kayıtlı komutlar, birçok eşlemede diziler, dosya gönderme, BREAK ve SysRq, DTR / "
         "RTS"),
        ("user-guide/line-history.md", "Line traffic history",
         "What a mapping records, replayed as a virtual device",
         "Hatların trafik geçmişi", "Bir eşlemenin kaydettikleri, sanal cihaz olarak oynatma"),
        ("user-guide/traffic-history.md", "Traffic history",
         "The History tab, downloads, sizes, other nodes",
         "Trafik geçmişi", "Geçmiş sekmesi, indirmeler, boyutlar, diğer düğümler"),
        ("user-guide/content-alerts.md", "Content alerts",
         "Rules that report a text or bytes in the traffic",
         "Trafik içeriği uyarıları", "Trafikteki bir metni ya da baytları bildiren kurallar"),
        ("user-guide/alert-mail.md", "Alert mail through Microsoft 365",
         "Notification e-mails with an app registration instead of a mailbox password",
         "Microsoft 365 ile bildirim e-postası",
         "Posta kutusu parolası yerine uygulama kaydıyla bildirim e-postaları"),
        ("user-guide/change-history.md", "Change history",
         "Versions of the configuration, differences, restore",
         "Değişiklik geçmişi", "Yapılandırmanın sürümleri, farklar, geri yükleme"),
        ("user-guide/can.md", "CAN buses: overview",
         "A USB-CAN adapter shared over the network as a bus, and what its page does",
         "CAN hatlarına genel bakış",
         "Ağda bir hat olarak paylaşılan USB-CAN adaptörü ve sayfasının yaptıkları"),
        ("CAN.md", "CAN buses in depth",
         "Setting up a bus, the developer-PC client, network protocols, bench results",
         "CAN hatları: ayrıntılı rehber",
         "Hat kurulumu, geliştirici PC'leri için istemci, ağ protokolleri, test sonuçları"),
        ("user-guide/bootloader.md", "Bootloader environment",
         "A board's U-Boot environment over its serial console (Preview)",
         "Önyükleyici ortamı", "Bir kartın U-Boot ortamı, seri konsolu üzerinden (Önizleme)"),
    )),
    ("Integrate", "Entegrasyon", (
        ("user-guide/rest-api.md", "REST API", "JSON at /api/v1 with tokens, OpenAPI, examples",
         "REST API", "/api/v1'de JSON, token'lar, OpenAPI, örnekler"),
        ("user-guide/ai-assistants.md", "AI assistants (MCP)",
         "An AI assistant lists the lines, reads device output and searches the history; every "
         "tool, limit and refusal",
         "Yapay zekâ asistanları (MCP)",
         "Bir yapay zekâ asistanı hatları listeler, cihaz çıktısını okur, geçmişte arar; bütün "
         "araçlar, sınırlar ve retler"),
        ("user-guide/ai-lab.md", "AI assistants in a lab",
         "An assistant works on the boards you choose: assistant tokens, a person's approval, take "
         "over, Claude Code, Cursor and VS Code",
         "Laboratuvarda yapay zekâ asistanları",
         "Bir asistan seçtiğiniz kartlarda çalışır: asistan token'ı, insan onayı, devralma; Claude "
         "Code, Cursor ve VS Code"),
        ("user-guide/modbus-mqtt.md", "Modbus and MQTT: overview",
         "How the Modbus gateway, Modbus points, MQTT, Home Assistant and Sparkplug B behave",
         "Modbus ve MQTT: genel bakış",
         "Modbus ağ geçidi, Modbus noktaları, MQTT, Home Assistant ve Sparkplug B nasıl davranır"),
        ("MODBUS-MQTT.md", "MQTT, Modbus, Sparkplug B: reference",
         "What is published and accepted, point by point",
         "MQTT, Modbus, Sparkplug B: başvuru",
         "Nokta nokta neyin yayımlanıp neyin kabul edildiği"),
        ("VIRTUAL-COM.md", "Virtual COM ports", "A local COM / tty port for a remote serial port",
         "Sanal COM portları", "Uzaktaki bir seri port için yerel bir COM / tty portu"),
        ("MONITORING.md", "Monitoring & Syslog",
         "Prometheus scrape/alert rules, Grafana dashboard, and RFC 5424 Syslog streaming",
         "İzleme & Syslog",
         "Prometheus toplama ve alarm kuralları, Grafana panosu, RFC 5424 Syslog akışı"),
        ("user-guide/archives.md", "Archive destinations",
         "The history kept elsewhere: folder, SFTP, FTPS, SMB, WebDAV, S3",
         "Arşiv hedefleri", "Geçmiş başka yerde: klasör, SFTP, FTPS, SMB, WebDAV, S3"),
        ("user-guide/command-line.md", "Command line",
         "Every command-line option and environment variable",
         "Komut satırı", "Her komut satırı seçeneği ve ortam değişkeni"),
    )),
    ("Secure and operate", "Güvenlik ve işletme", (
        ("user-guide/security.md", "Security",
         "Passwords, TLS, roles, before opening it to a network",
         "Güvenlik", "Parolalar, TLS, roller, ağa açmadan önce"),
        ("SSO.md", "LDAP / AD and OIDC sign-in",
         "Single sign-on against a directory or an OIDC provider, and who may sign in",
         "LDAP / AD ve OIDC ile giriş",
         "Bir dizine ya da bir OIDC sağlayıcısına karşı tek oturum açma, kimin girebileceği"),
        ("REVERSE-PROXY.md", "Reverse proxy",
         "nginx, Apache, Caddy, Traefik and IIS in front of the UI",
         "Reverse proxy", "Arayüzün önünde nginx, Apache, Caddy, Traefik ve IIS"),
        ("user-guide/cluster.md", "LAN cluster", "Trust between nodes, upgrading a cluster",
         "LAN cluster", "Düğümler arası güven, kümeyi yükseltme"),
        ("user-guide/updates.md", "Updates",
         "The release check, Install, the cluster, the Linux updater",
         "Güncellemeler", "Sürüm denetimi, Kur, küme, Linux güncelleyicisi"),
        ("user-guide/fleet-updates.md", "Automatic and fleet updates",
         "Automatic patch installs, update rings, many nodes",
         "Otomatik ve filo güncellemeleri",
         "Otomatik yama kurulumu, güncelleme halkaları, birçok düğüm"),
        ("user-guide/upgrading.md", "Upgrading",
         "What an upgrade changes: config.json, the REST API, the web UI, going back, mixed "
         "clusters",
         "Yükseltme",
         "Bir yükseltmenin değiştirdikleri: config.json, REST API, web arayüzü, geri dönme, "
         "karışık sürümlü kümeler"),
        ("user-guide/configuration.md", "Configuration & state files",
         "The data folder, config.json, backups, logs, secrets",
         "Yapılandırma & durum dosyaları",
         "Veri klasörü, config.json, yedekler, günlükler, gizli bilgiler"),
        ("PRIVACY.md", "Personal data", "What is stored, what leaves the host",
         "Kişisel veriler", "Nelerin saklandığı, bilgisayardan nelerin çıktığı"),
        ("user-guide/license.md", "License", "AGPL-3.0 or commercial, the tests",
         "Lisans", "AGPL-3.0 ya da ticari, testler"),
    )),
    ("For packagers", "Paketleyiciler için", (
        ("maintainers/PACKAGING.md", "Packaging", "For distribution packagers",
         "Paketleme", "Dağıtım paketleyicileri için"),
        ("maintainers/SIGNING.md", "Code signing", "Signing the Windows executable",
         "Kod imzalama", "Windows'un çalıştırılabilir dosyasını imzalama"),
    )),
)

EN_START = """\
---
title: "Documentation"
description: "The ser2netweb documentation: the user guide, step-by-step use cases and topic guides for serial ports and CAN buses on the network, managed from a web page."
---

# ser2netweb documentation

Serial ports and CAN buses on the network, managed from a web page.
[Project page]({home}) · [Releases]({repo}/releases) · [Changelog]({repo}/blob/main/CHANGELOG.md) ·
[Source code]({repo}) · [Türkçe](tr/index.md)

New here? Start with the guide's [reading path](user-guide/index.md#start-here).

{groups}

## For scripts and AI assistants

Every page is also served as Markdown at the path of its source file
(<{site}user-guide/install.md> for <{site}user-guide/install/>), and every English page is in
one file: [llms-full.txt]({home}llms-full.txt).
"""

TR_START = """\
---
title: "Belgeler"
description: "ser2netweb belgeleri: kullanım rehberi, adım adım kullanım örnekleri ve seri portları ile CAN hatlarını ağda bir web sayfasından yönetmek için konu rehberleri."
---

# ser2netweb belgeleri

Seri portlar ve CAN hatları ağda, bir web sayfasından yönetilir.
[Proje sayfası]({home}tr/) · [Sürümler]({repo}/releases) · [Değişiklikler]({repo}/blob/main/CHANGELOG.md) ·
[Kaynak kod]({repo}) · [English](../index.md)

İlk kez mi kullanıyorsunuz? Rehberin [okuma sırasıyla](kilavuz/index.md#buradan-başlayın) başlayın.

{groups}

## Betikler ve yapay zekâ asistanları için

Her sayfa, kaynak dosyasının yolunda Markdown olarak da sunulur
(<{site}tr/kilavuz/install/> için <{site}tr/kilavuz/install.md>); İngilizce sayfaların hepsi
tek dosyada: [llms-full.txt]({home}llms-full.txt).
"""

# ](target) and ](<target>) of inline links and images
LINK = re.compile(r"(\]\()(<[^>\n]*>|[^)\s]+)")
SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
IMG = re.compile(r"<img\s([^>]*?)\s*/?>")
URL_LOC = re.compile(r"\s*<url>\s*<loc>([^<]*)</loc>.*?</url>", re.S)

# what one build collects (mkdocs serve builds again: reset in on_config)
_state: dict = {}


def twin(src: str) -> tuple[str, str] | None:
    """(English page, Turkish page) of a page of docs/ (either of the two), None for the
    one-page guides' index pages and a file that is no page of the documentation."""
    if src in STUBS:
        return None
    for en, tr in TWINS:
        if src.startswith(tr):
            rest = src[len(tr):]
        elif src.startswith(en) and not src.startswith("tr/"):
            rest = src[len(en):]
        else:
            continue
        return (en + rest, tr + rest) if rest.endswith(".md") and "/" not in rest else None
    return None


# the <meta name="description"> of a page without its own: its entry in GROUPS, in its language
DESCRIPTIONS = {
    page: f"{title} (ser2netweb): {text}."
    for _en, _tr, pages in GROUPS for name, en_title, en_text, tr_title, tr_text in pages
    for page, title, text in ((name, en_title, en_text),
                              ((twin(name) or ("", ""))[1], tr_title, tr_text)) if page}


def start_groups(lang: str) -> str:
    """The groups of a start page (index.md, tr/index.md): a heading each and its pages,
    the use cases under theirs; the Turkish one has the Turkish titles and links the twins."""
    out = []
    for en, tr, pages in GROUPS:
        lines = [f"## {en if lang == 'en' else tr}", ""]
        for name, title, text, tr_title, tr_text in pages:
            target = name
            if lang == "tr":
                pair = twin(name)
                if pair is None:
                    raise PluginError(f"website/docs_hooks.py: {name} has no Turkish twin")
                title, text, target = tr_title, tr_text, posixpath.relpath(pair[1], "tr")
            if name.startswith("use-cases/") and name != "use-cases/index.md":
                lines.append(f"    - [{title}]({target}): {text}")
            else:
                lines.append(f"- **[{title}]({target})**: {text}")
        out.append("\n".join(lines))
    return "\n\n".join(out)


def load_redirects() -> dict:
    """website/guide-redirects.json: {"GUIDE.md": {anchor: "user-guide/x.md#y"},
    "tr/REHBER.md": …}"""
    with open(REDIRECTS, encoding="utf-8") as fh:
        data = json.load(fh)
    return {k: v for k, v in data.items() if k in STUBS}


def page_url(src: str) -> str:
    """A docs/ file's address on the site, relative to /docs/ (directory URLs):
    user-guide/index.md -> user-guide/, user-guide/x.md -> user-guide/x/, index.md -> ""."""
    path, sep, anchor = src.partition("#")
    stem = path[:-len(".md")]
    if stem == "index" or stem.endswith("/index"):
        stem = stem[:-len("index")]
    else:
        stem += "/"
    return stem + sep + anchor


def relative(dest: str, base: str) -> str:
    """The address of docs/ file dest (with #anchor) relative to the page of docs/ file base."""
    path, sep, anchor = page_url(dest).partition("#")
    rel = posixpath.relpath(path or ".", page_url(base).rstrip("/") or ".")
    rel = "./" if rel == "." else rel + ("/" if path.endswith("/") or not path else "")
    return rel + sep + anchor


def split_redirects() -> dict[str, dict[str, str]]:
    """SPLIT as {page: {old anchor: its Turkish twin (#anchor)}}."""
    out = {}
    for src, (half, sections) in SPLIT.items():
        turkish = twin(src)[1]
        out[src] = {half: turkish, **{a: f"{turkish}#{a}" for a in sections}}
    return out


def redirect_script(redirects: dict) -> str:
    """The script of the old guides' index pages: their anchor -> the new page's address,
    relative to the index page (/docs/GUIDE/, /docs/tr/REHBER/); and of a page split into
    twins (SPLIT): its Turkish half's anchors -> the Turkish page."""
    maps = {STUBS[stub]: {anchor: relative(dest, stub) for anchor, dest in mapping.items()}
            for stub, mapping in redirects.items()}
    maps.update({src: {anchor: relative(dest, src) for anchor, dest in mapping.items()}
                 for src, mapping in split_redirects().items()})
    data = json.dumps(maps, ensure_ascii=False, indent=0, sort_keys=True)
    return f"""\
/* ser2netweb documentation: the one-page guide's links (/docs/GUIDE/#anchor,
   /docs/tr/REHBER/#anchor) go on to the page the section is on now, and the Turkish
   half of a page that was in both languages (/docs/PRIVACY/#türkçe) to its Turkish
   page. Made by website/docs_hooks.py from website/guide-redirects.json. */
(function () {{
  var maps = {data};
  var script = document.currentScript;
  var map = script && maps[script.getAttribute("data-guide")];
  if (!map) return;
  var anchor = location.hash.slice(1);
  try {{ anchor = decodeURIComponent(anchor); }} catch (e) {{ return; }}
  if (Object.prototype.hasOwnProperty.call(map, anchor)) location.replace(map[anchor]);
}})();
"""


def git_dates(root: str = ROOT) -> dict[str, str] | None:
    """The date (YYYY-MM-DD) of each file's last commit, None in a shallow clone (each
    file would get the clone's one date) or without git."""
    git = shutil.which("git")
    if not git:
        return None
    try:
        shallow = subprocess.run([git, "rev-parse", "--is-shallow-repository"], cwd=root,
                                 capture_output=True, text=True, check=True).stdout.strip()
        if shallow != "false":
            return None
        # (--no-renames: no file contents to compare in the website job's blob:none clone)
        log = subprocess.run([git, "log", "--no-renames", "--format=%x00%cs", "--name-only",
                              "--", "docs", "website/docs_hooks.py"], cwd=root,
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    dates: dict[str, str] = {}
    for block in log.split("\x00")[1:]:
        lines = block.strip().splitlines()
        if not lines:
            continue
        for name in lines[1:]:
            dates.setdefault(name.strip(), lines[0].strip())
    return dates


def png_size(path: str) -> tuple[int, int] | None:
    try:
        with open(path, "rb") as fh:
            head = fh.read(24)
    except OSError:
        return None
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", head[16:24])


def images(html: str, page_uri: str, docs_dir: str) -> str:
    """The article's images with width/height (no layout shift when they load) and, past
    the top of the page, loading="lazy"."""
    start = html.find("<article")
    end = html.find("</article>", start)
    if start < 0 or end < 0:
        return html
    body = html[start:end]

    def fix(m: re.Match) -> str:
        attrs = m.group(1)
        src = re.search(r'\bsrc="([^"]+)"', attrs)
        extra = ""
        if src and "width=" not in attrs and not SCHEME.match(src.group(1)):
            # (relative to the page's address, user-guide/x/ for user-guide/x.md)
            path = posixpath.normpath(posixpath.join(page_url(page_uri), src.group(1)))
            size = png_size(os.path.join(docs_dir, *path.split("/")))
            if size:
                extra += f' width="{size[0]}" height="{size[1]}"'
        if "loading=" not in attrs and m.start() > EAGER:
            extra += ' loading="lazy"'
        return f"<img {attrs}{extra} />"

    return html[:start] + IMG.sub(fix, body) + html[end:]


def on_config(config):
    _state.clear()
    _state.update(redirects=load_redirects(), markdown={}, nav=[], dates=git_dates())
    return config


def on_files(files: Files, config) -> Files:
    for uri, content in (
            ("index.md", EN_START.format(home=HOME, repo=REPOSITORY, site=config["site_url"],
                                         groups=start_groups("en"))),
            ("tr/index.md", TR_START.format(home=HOME, repo=REPOSITORY, site=config["site_url"],
                                            groups=start_groups("tr")))):
        files.append(File.generated(config, uri, content=content))
    files.append(File.generated(config, "assets/icon.png",
                                abs_src_path=os.path.join(ROOT, "packaging", "assets", "ser2netweb.png")))
    files.append(File.generated(config, REDIRECT_JS,
                                content=redirect_script(_state["redirects"])))
    files.append(File.generated(config, DOCS_CSS,
                                abs_src_path=os.path.join(ROOT, "website", "docs.css")))
    # every page in English and in Turkish
    pages = {f.src_uri for f in files.documentation_pages()}
    for src in sorted(pages - set(STUBS)):
        pair = twin(src)
        if pair is None:
            raise PluginError(f"docs/{src}: not in a folder of website/docs_hooks.py's TWINS")
        missing = [p for p in pair if p not in pages]
        if missing:
            raise PluginError(f"docs/{src}: its twin docs/{missing[0]} is missing")
    return files


def on_nav(nav, config, files):
    _state["nav"] = [p.file.src_uri for p in nav.pages]
    return nav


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
    text = "".join(out)
    src = page.file.src_uri
    if src in STUBS:
        page.meta["search"] = {"exclude": True}
    if not page.meta.get("description") and src in DESCRIPTIONS:
        # a topic guide without front matter (GitHub would show it as a table): its line of
        # the start page, not the site's one description for every such page
        page.meta["description"] = DESCRIPTIONS[src]
    head = "".join(f"{k}: {json.dumps(page.meta[k], ensure_ascii=False)}\n"
                   for k in ("title", "description") if page.meta.get(k))
    _state.setdefault("markdown", {})[src] = (f"---\n{head}---\n\n" if head else "") + text
    dates = _state.get("dates") or {}
    source = "website/docs_hooks.py" if page.file.generated_by else f"docs/{src}"
    if source in dates:  # (else the build's date: a file not committed yet)
        page.update_date = dates[source]
    return text


def on_page_content(html: str, page, config, files) -> str:
    """The old guides' index pages keep every heading id the redirect map knows; the Turkish
    twin of a page split into twins has the headings its old anchors go to."""
    src = page.file.src_uri
    ids, todo = set(), list(page.toc)
    while todo:
        item = todo.pop()
        ids.add(item.id)
        todo.extend(item.children)
    if src in STUBS:
        missing = sorted(ids - set(_state["redirects"][src]))
        if missing:
            raise PluginError(f"{src}: headings not in website/guide-redirects.json: {missing}")
    for split, mapping in split_redirects().items():
        if src == twin(split)[1]:
            missing = sorted(a for d in mapping.values() for _p, s, a in [d.partition("#")]
                             if s and a not in ids)
            if missing:
                raise PluginError(f"{src}: no headings {missing} (website/docs_hooks.py SPLIT)")
    return html


def on_post_page(output: str, page, config) -> str:
    """The Turkish pages (tr/) as lang="tr" (the theme writes the site's language, en); the
    search dialog's name; image sizes; the old guides' redirect and the split page's."""
    src = page.file.src_uri
    lang = "tr" if src.startswith("tr/") else "en"
    if lang == "tr":
        output = output.replace('<html lang="en"', '<html lang="tr"', 1)
    output = output.replace(SEARCH_DIALOG, f'{SEARCH_DIALOG} aria-label="{SEARCH_LABEL[lang]}"', 1)
    if src in STUBS or src in SPLIT:
        script = posixpath.relpath(REDIRECT_JS, page_url(src).rstrip("/"))
        head = [f'<script src="{script}" data-guide="{STUBS.get(src, src)}"></script>']
        if src in STUBS:
            head.insert(0, '<meta name="robots" content="noindex">')
        output = output.replace("</head>", "\n".join(head) + "\n</head>", 1)
    return images(output, src, config["docs_dir"])


def sitemap(xml: str, site: str, dates: bool, pages: list[str]) -> str:
    """MkDocs' sitemap without the old guides' index pages (noindex), with the hreflang
    twins of each page (pages: the docs/ files of the navigation, both in the sitemap), and
    without <lastmod> when the dates are unknown."""
    stubs = {site + page_url(s) for s in STUBS}
    sources = {site + page_url(p): p for p in pages}
    listed = {m.group(1).strip() for m in URL_LOC.finditer(xml)}

    def url(m: re.Match) -> str:
        loc = m.group(1).strip()
        if loc in stubs:
            return ""
        block = m.group(0)
        pair = twin(sources[loc]) if loc in sources else None
        if pair and {site + page_url(p) for p in pair} <= listed:
            en, tr = (site + page_url(p) for p in pair)
            links = "".join(f'\n         <xhtml:link rel="alternate" hreflang="{lang}" href="{href}"/>'
                            for lang, href in (("en", en), ("tr", tr), ("x-default", en)))
            block = block.replace("</url>", f"{links}\n    </url>")
        return block

    xml = URL_LOC.sub(url, xml)
    xml = xml.replace('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
                      '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
                      'xmlns:xhtml="http://www.w3.org/1999/xhtml">', 1)
    if not dates:  # a shallow clone: no <lastmod> rather than a wrong one
        xml = re.sub(r"\s*<lastmod>[^<]*</lastmod>", "", xml)
    return xml


def absolute(markdown: str, src: str, site: str) -> str:
    """The links of a page's Markdown as absolute addresses (for llms-full.txt): pages of
    docs/ as their site address, other files of docs/ as theirs."""
    def fix(m: re.Match) -> str:
        target = m.group(2)
        bare = target[1:-1] if target.startswith("<") else target
        if SCHEME.match(bare) or bare.startswith("/"):
            return m.group(0)
        path, sep, anchor = bare.partition("#")
        if not path:
            return f"{m.group(1)}{site}{page_url(src).partition('#')[0]}{sep}{anchor}"
        joined = posixpath.normpath(posixpath.join(posixpath.dirname(src), path))
        url = page_url(joined) if joined.endswith(".md") else joined
        return f"{m.group(1)}{site}{url.partition('#')[0]}{sep}{anchor}"

    out, fenced = [], False
    for line in markdown.splitlines(keepends=True):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        out.append(line if fenced else LINK.sub(fix, line))
    return "".join(out)


LANG_LINE = re.compile(r"^\*\*🌐 .*\*\*\n\n?", re.M)
FRONT = re.compile(r"\A---\n.*?\n---\n\n?", re.S)


def llms_full(pages: list[str], markdown: dict[str, str], site: str) -> str:
    """Every English page in the order of the navigation: its title, its address, its text."""
    parts = ["# ser2netweb documentation\n\n"
             "> ser2netweb: serial ports and CAN buses on the network, managed from a web page. "
             f"Every English page of {site} in one file, in the order of the site's navigation: "
             "each page starts with its title and its address. Each page alone, as Markdown: "
             f"the path of its source under {site} ({site}user-guide/install.md). Turkish pages: "
             f"{site}tr/.\n"]
    for src in pages:
        if src.startswith("tr/") or src in STUBS or src not in markdown:
            continue
        text = LANG_LINE.sub("", FRONT.sub("", markdown[src]), count=1).strip("\n")
        text = absolute(text, src, site)
        lines = text.split("\n")
        h1 = next((i for i, line in enumerate(lines) if line.startswith("# ")), None)
        source = f"Source: {site}{page_url(src)}"
        if h1 is None:
            lines[:0] = [f"# {src}", source, ""]
        else:
            lines.insert(h1 + 1, source)
        parts.append("\n---\n\n" + "\n".join(lines) + "\n")
    return "".join(parts)


def on_post_build(config) -> None:
    site_dir = config["site_dir"]
    site = config.get("site_url") or "/"
    for src, text in _state.get("markdown", {}).items():
        dest = os.path.join(site_dir, *src.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    with open(os.path.join(site_dir, LLMS_FULL), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(llms_full(_state.get("nav", []), _state.get("markdown", {}), site))
    path = os.path.join(site_dir, "sitemap.xml")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            xml = sitemap(fh.read(), site, _state.get("dates") is not None,
                          _state.get("nav", []))
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(xml)
        with open(path + ".gz", "wb") as fh:
            fh.write(gzip.compress(xml.encode("utf-8"), mtime=0))
