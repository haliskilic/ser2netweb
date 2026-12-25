"""docs/PRIVACY.md and its Turkish twin docs/tr/PRIVACY.md say what the code does.

The pages list how long each store keeps data and the settings that keep less, in English
and in Turkish. This checks their numbers against the constants they come from, that the
settings they name exist under those names in the UI (both languages), and that what they call
off by default is. The update check is the one thing on by default that sends something: the
page says so, what it sends (User-Agent, when) and how it is switched off. Every folder of
the data folder that the guide lists is on the pages too, unless it holds nothing about a
person (NOT_PERSONAL). Change the code and this fails until the page says the same.

Run: python3 tests/packaging/test_privacy_doc.py
"""
import json
import os
import re

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT

from ser2netweb import state
from ser2netweb.config import (
    BACKUPS_KEPT, SESSION_TIMEOUT_DEFAULT_S, AppConfig, MappingOptions, MqttSettings,
)
from ser2netweb.state import LOG_STDOUT_ENV
from ser2netweb.updates import USER_AGENT, service

DOCS = (os.path.join(ROOT, "docs", "PRIVACY.md"), os.path.join(ROOT, "docs", "tr", "PRIVACY.md"))
MB = 1024 * 1024
# folders of the data folder (docs/user-guide/configuration.md) without personal data of
# their own: a CAN bus's databases, certificates, a downloaded release (what it notes of an
# approval is under "What leaves the host"), a file on its way to a device
NOT_PERSONAL = {"can", "tls", "updates", "transfers"}


def _text() -> tuple[str, str]:
    """The English page and the Turkish one, each on one line."""
    out = []
    for doc in DOCS:
        with open(doc, encoding="utf-8") as fh:
            out.append(" ".join(fh.read().split()))
    return out[0], out[1]


def test_numbers():
    en, tr = _text()
    assert state.ALL_LOG_MAX_BYTES == 10 * MB and state.ALL_LOG_BACKUPS == 5
    assert "rotated at 10 MB, 5 old files kept" in en and "10 MB'ta döner, 5 eski dosya" in tr
    assert state.AUDIT_LOG_MAX_BYTES == 5 * MB
    assert "rotated at 5 MB, 1 old file kept" in en and "5 MB'ta döner, 1 eski dosya" in tr
    assert f"the newest {BACKUPS_KEPT}" in en and f"en yeni {BACKUPS_KEPT}" in tr
    assert state.LOG_MAX_AGE_DAYS == 15 and state.LOG_MAX_BYTES == 100 * MB
    assert "15 days or 100 MB" in en and "15 gün ya da 100 MB" in tr
    opts = MappingOptions()
    assert (opts.trace_max_mb, opts.trace_keep) == (10.0, 3) and not opts.trace_both
    assert "10 MB × 3 old files" in en and "10 MB × 3 eski dosya" in tr
    assert SESSION_TIMEOUT_DEFAULT_S == 8 * 3600
    assert "8 hours by default" in en and "varsayılan 8 saat" in tr
    assert (state.FAILED_LOGIN_RECORDS, state.FAILED_LOGIN_WINDOW_S) == (20, 600)
    assert "(20 failed sign-ins in 10 minutes)" in en and "(10 dakikada 20 başarısız giriş)" in tr
    with open(os.path.join(ROOT, "ser2netweb", "web", "routes", "system.py"), encoding="utf-8") as fh:
        assert "max_age=365 * 86400" in fh.read(), "the language cookie's lifetime"
    assert "the language (1 year)" in en and "dil (1 yıl)" in tr
    from ser2netweb.config import BACKUPS_MIN_KEPT
    assert state.AUDIT_FILES_KEPT == 5 and "up to 5 old files" in en and "en fazla 5 eski dosya" in tr
    assert BACKUPS_MIN_KEPT == 5 and "never the newest 5" in en and "en yeni 5 hiçbir zaman" in tr
    assert (state.LOG_VIEW_LINES, state.LOG_TRIM_TO) == (1000, 0.9)
    assert "the last 1000 lines stay, a file over the size is cut to 90 MB" in en
    assert "son 1000 satır kalır, boyutu aşan dosya 90 MB'a kısaltılır" in tr
    with open(os.path.join(ROOT, "ser2netweb", "web", "routes", "login.py"), encoding="utf-8") as fh:
        assert "max_age=600" in fh.read(), "the SSO state cookie's lifetime"
    assert "its state (10 minutes)" in en and "durumu (10 dakika)" in tr
    from ser2netweb.config import UPDATE_CHECK_H_DEFAULT
    assert UPDATE_CHECK_H_DEFAULT == 24 and service.FIRST_DELAY_S == (900.0, 2700.0)
    assert service.JITTER_MAX_S == 3600.0
    assert "15 to 45 minutes after a start, then once every 24 hours" in en
    assert "plus up to an hour at random" in en and "rastgele en çok bir saat" in tr
    assert "açılıştan 15 ila 45 dakika sonra, sonra her 24 saatte bir" in tr
    assert USER_AGENT == "ser2netweb"
    assert "`User-Agent: ser2netweb`" in en and "`User-Agent: ser2netweb`" in tr
    print("PRIVACY.md: rotation sizes, backups kept, log and trace limits, cookie lifetimes, "
          "the failed sign-in limit and when the update check asks what match the code "
          "(EN + TR)  OK")


def test_folders():
    with open(os.path.join(ROOT, "docs", "user-guide", "configuration.md"), encoding="utf-8") as fh:
        listed = set(re.findall(r"^- `([a-z]+)/", fh.read(), re.M))
    assert {"backups", "logs", "traces", "history", "jobs", "bootenv"} <= listed, listed
    for lang, text in zip(("EN", "TR"), _text()):
        table = set(re.findall(r"\| `([a-z]+)/", text))
        assert not (missing := listed - NOT_PERSONAL - table), f"{lang}: no table row for {missing}"
    from ser2netweb.bootenv.snapshots import KEEP_PER_MAPPING
    from ser2netweb.sequences.store import BYTES_KEEP, JOBS_KEEP
    en, tr = _text()
    assert f"the last {JOBS_KEEP} jobs or {BYTES_KEEP // MB} MB" in en, "the jobs kept (EN)"
    assert f"son {JOBS_KEEP} iş ya da {BYTES_KEEP // MB} MB" in tr, "the jobs kept (TR)"
    assert f"the last {KEEP_PER_MAPPING} per mapping" in en, "the snapshots kept (EN)"
    assert f"eşleme başına son {KEEP_PER_MAPPING}" in tr, "the snapshots kept (TR)"
    for text, access, erasing, after in ((en, "## Access requests", "## Erasing", "## For your"),
                                         (tr, "## Erişim talepleri", "## Silme", "## Kayıtlarınız")):
        a, b, c = (text.index(h) for h in (access, erasing, after))
        for folder in ("`jobs/", "`bootenv/"):
            assert folder in text[a:b] and folder in text[b:c], f"{folder}: {access}, {erasing}"
    print("PRIVACY.md: every folder with personal data, how much of the jobs and snapshots is "
          "kept, and both in the access and erasing steps (EN + TR)  OK")


def test_settings_named():
    en, tr = _text()
    with open(os.path.join(ROOT, "ser2netweb", "web", "templates", "settings.html"), encoding="utf-8") as fh:
        page = fh.read()
    with open(os.path.join(ROOT, "ser2netweb", "locale", "tr.json"), encoding="utf-8") as fh:
        catalog = json.load(fh)
    labels = ["Web UI requests in all.log", "Remove it from the backups", "Sign-in notice",
              "Remove LDAP / OIDC accounts not signed in for (days)", "Retention"]
    for label in labels:
        assert f'_("{label}")' in page, label
        assert f"*{label}*" in en, label
        assert f"*{catalog[label].replace(' (gün)', '')}" in tr, (label, catalog[label])
    starts = {"Leave out personal data": "Leave out personal data",   # (3.10.0: its hint apart)
              "Send each recipient a message of their own": "Send each recipient a message of"}
    for short, full in starts.items():
        key = next(k for k in catalog if k.startswith(full))
        assert f"*{short}*" in en and f"*{catalog[key].split(' (')[0].split(':')[0]}*" in tr, short
    assert f"`{LOG_STDOUT_ENV}=off`" in en and f"`{LOG_STDOUT_ENV}=off`" in tr
    for event in ("Client connected", "Failed sign-in to this UI",
                  "Serial device lost", "Mapping failed to start"):
        assert event in en, event
    # the update check's settings, as Settings -> Updates names them
    assert '_("Updates")' in page and "*Updates*" in en and f"*{catalog['Updates']}*" in tr
    for label in ("Off: don’t check", "Mode"):
        assert f'_("{label}")' in page, label
        assert f"*{label}*" in en and f"*{catalog[label]}*" in tr, label
    compare = next(k for k in catalog if k.startswith("Compare a folder’s or web server’s"))
    assert f'_("{compare}")' in page
    assert f"*{compare.split(' (')[0]}*" in en, compare
    assert f"*{catalog[compare].split(' (')[0]}*" in tr, catalog[compare]
    # (3.10.0: the events' names without their explanations, which are hints of their own)
    assert "*New ser2netweb release*" in en and \
        f"*{catalog['New ser2netweb release']}*" in tr
    print("PRIVACY.md: the settings it names exist under those names (EN + TR)  OK")


def test_off_by_default():
    cfg = AppConfig()
    assert not cfg.notifications.enabled and not cfg.cluster.enabled
    assert not cfg.syslog.enabled and cfg.syslog.tls_verify is True
    assert not cfg.syslog.mask_personal_data
    assert not MqttSettings().enabled
    assert not cfg.notifications.mask_personal_data and not cfg.notifications.email_separately
    assert cfg.admin_ui.request_log == "all" and not cfg.admin_ui.login_notice
    assert cfg.external_users_expire_days == 0
    en, tr = _text()
    assert re.search(r"Notifications\*\* \(Settings → \*Notifications\*, off by default\)", en)
    assert "**Syslog (RFC 5424)** (Settings → *Syslog (RFC 5424)*, off by default)" in en
    assert "**Syslog (RFC 5424)** (Ayarlar → *Syslog (RFC 5424)*, varsayılan kapalı)" in tr
    assert "LAN cluster** (off by default)" in en and "LAN cluster** (varsayılan kapalı)" in tr
    # the one exception, named as such: the update check is on (notify, from GitHub)
    assert cfg.updates.mode == "notify" and [s.kind for s in cfg.updates.sources] == ["github"]
    assert "Only what you set up, and the update check; nothing else is on by default" in en
    assert "**Update check** (Settings → *Updates*, on by default since 3.3.0)" in en
    assert "**Güncelleme kontrolü** (Ayarlar → *Güncellemeler*, 3.3.0'dan beri varsayılan açık)" in tr
    assert '`"updates": {"mode": "off"}`' in en and '`"updates": {"mode": "off"}`' in tr
    assert "off, nothing at all is sent" in en and "kapalıyken hiçbir şey gönderilmez" in tr
    assert "no update\n  check" not in en and "no update check, no usage" not in en
    print("PRIVACY.md: notifications, the cluster, MQTT and the new settings are off by "
          "default, as it says; the update check is on, said so, with how to turn it off  OK")


def main():
    test_numbers()
    test_folders()
    test_settings_named()
    test_off_by_default()
    print("\nPASS: docs/PRIVACY.md and docs/tr/PRIVACY.md match the code")


if __name__ == "__main__":
    main()
