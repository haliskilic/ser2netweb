"""config.json's `updates` section (ser2netweb/config.py: UpdateSettings).

  * a config without it (3.2 and older) reads as mode notify with the GitHub source, and
    a save leaves it out of config.json as long as it is the default (an older release then
    finds nothing it doesn't know); a changed one is written and read back the same;
  * a value that can't be used gets its default and a load note, never a refusal: a mode or
    a source kind that doesn't exist, a relative folder, an ftp:// or credentialed URL, a
    duplicate, too many sources, a check interval out of 1..168 hours, window days, start
    and length that make no sense, a section that is no object; unknown keys are noted as
    such; an unreadable source list means no source (never GitHub in its place);
  * validate() (what a save enforces) refuses the same values in the UI's words, in
    Turkish too;
  * the update ring (3.5.0): a 3.4 config without it reads as the main ring with no wait
    and saves as it was; ring and ring_wait_days are written only when not the default;
  * Settings -> Updates' source lines: "github", "folder <path>", "url <address>",
    "peer <node>", a bare address or absolute path; anything else is refused;
  * the three update events are notification events, none of them on by default.

Run: python3 tests/updates/test_update_config.py
"""
import json
import os
import tempfile

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (the repo root on sys.path)

from ser2netweb import i18n
from ser2netweb.config import (
    NOTIFY_DEFAULT_EVENTS, NOTIFY_EVENTS, UPDATE_SOURCES_MAX, AppConfig, ConfigError,
    ConfigStore, UpdateSettings, UpdateSource, UpdateWindow, elsewhere_folder, full_path,
    update_folder_problem, update_source_from_line,
)

ABS = "C:\\updates" if os.name == "nt" else "/srv/updates"


def test_defaults_and_old_configs():
    for raw in ({}, {"updates": None}, {"updates": {}}):
        cfg = AppConfig.from_dict(raw)
        u = cfg.updates
        assert u.mode == "notify" and [s.kind for s in u.sources] == ["github"], raw
        assert u.check_every_h == 24 and u.require_github_match is True, raw
        assert u.window.days == ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], raw
        assert (u.window.start, u.window.length_min) == ("02:00", 60), raw
        assert not cfg.load_notes, (raw, cfg.load_notes)
        assert "updates" not in cfg.to_dict(), "the default is not written"
    assert UpdateSettings().active and not UpdateSettings(mode="off").active
    AppConfig().validate()
    print("no updates section (3.2): notify from GitHub, every 24 h; the default is not "
          "written  OK")


def test_written_when_changed():
    with tempfile.TemporaryDirectory() as tmp:
        store = ConfigStore(os.path.join(tmp, "config.json"))
        cfg = AppConfig()
        store.save(cfg)
        with open(store.path, encoding="utf-8") as fh:
            assert "updates" not in json.load(fh), "a 3.2 release must not meet it"
        cfg.updates = UpdateSettings(
            mode="off", sources=[UpdateSource("folder", path=ABS),
                                 UpdateSource("url", url="https://mirror.example/s2n/"),
                                 UpdateSource("github"), UpdateSource("peer", node="0123abcd")],
            check_every_h=6, window=UpdateWindow(["sat", "sun"], "03:30", 90),
            require_github_match=False)
        store.save(cfg)
        with open(store.path, encoding="utf-8") as fh:
            saved = json.load(fh)["updates"]
        assert saved == {"mode": "off", "check_every_h": 6, "require_github_match": False,
                         "allow_peer_install": False,
                         "sources": [{"kind": "folder", "path": ABS},
                                     {"kind": "url", "url": "https://mirror.example/s2n/"},
                                     {"kind": "github"}, {"kind": "peer", "node": "0123abcd"}],
                         "window": {"days": ["sat", "sun"], "start": "03:30",
                                    "length_min": 90, "missed": "wait"}}, saved
        back = AppConfig.from_dict(json.load(open(store.path, encoding="utf-8")))
        assert back.updates == cfg.updates and not back.load_notes, back.load_notes
        cfg.updates = UpdateSettings()  # back to the default: out of the file again
        store.save(cfg)
        with open(store.path, encoding="utf-8") as fh:
            assert "updates" not in json.load(fh)
    print("a changed section is written and read back the same; back at the default it "
          "is left out again  OK")


def test_notes_never_a_refusal():
    raw = {"updates": {
        "mode": "Sometimes", "check_every_h": 500, "require_github_match": "yes",
        "sources": [{"kind": "folder", "path": "relative/dir"}, "github",
                    {"kind": "url", "url": "ftp://mirror.example/"},
                    {"kind": "url", "url": "https://user:pw@mirror.example/"},
                    {"kind": "teleport"}, {"kind": "github", "colour": "red"}, 42,
                    {"kind": "peer"}, {"kind": "folder", "path": ABS}],
        "window": {"days": ["Mon", "funday"], "start": "25:61", "length_min": 5},
        "colour": "blue"}}
    cfg = AppConfig.from_dict(raw)
    u = cfg.updates
    notes = "\n".join(cfg.load_notes)
    assert u.mode == "notify" and "updates.mode \"Sometimes\" is not one of" in notes, notes
    assert u.check_every_h == 168 and "check_every_h 500 is not 1..168 hours: 168" in notes
    assert u.require_github_match is True, "a protective switch: text keeps it on"
    assert [(s.kind, s.where()) for s in u.sources] == [("github", ""), ("folder", ABS)], u
    for part in ("sources[0]: The update folder \"relative/dir\" is not an absolute path",
                 "sources[2]: The update URL \"ftp://mirror.example/\" is not an http",
                 "sources[3]: The update URL", "user name or password",
                 "sources[4].kind \"teleport\" is not one of",
                 "sources[5]: github is listed already",
                 "sources[6] 42 is not an object", "sources[7]: A cluster node"):
        assert part in notes, (part, notes)
    assert u.window.days == ["mon"] and u.window.start == "02:00" and u.window.length_min == 15
    assert {"updates.colour", "updates.sources[5].colour"} <= set(cfg.unknown_keys), \
        cfg.unknown_keys
    u.validate()   # what it reads as is valid
    # a section or a list that is nothing like one
    for bad, says in (({"updates": "everything"}, "is not a JSON object: the default"),
                      ({"updates": {"sources": 7}}, "is not a JSON list: no update source"),
                      ({"updates": {"window": [1]}}, "updates.window [1] is not a JSON object")):
        cfg = AppConfig.from_dict(bad)
        assert any(says in n for n in cfg.load_notes), (bad, cfg.load_notes)
    cfg = AppConfig.from_dict({"updates": {"sources": 7}})
    assert cfg.updates.sources == [], "never GitHub in place of what can't be read"
    cfg = AppConfig.from_dict({"updates": {"sources": [{"kind": "folder", "path": ABS}] * 2
                                           + [{"kind": "url", "url": f"https://m{i}.example/"}
                                              for i in range(UPDATE_SOURCES_MAX + 2)]}})
    assert len(cfg.updates.sources) == UPDATE_SOURCES_MAX, cfg.updates.sources
    assert any(f"more than {UPDATE_SOURCES_MAX} update sources" in n for n in cfg.load_notes)
    # a string source list and a single source object are taken as one entry
    assert [s.kind for s in AppConfig.from_dict({"updates": {"sources": "github"}})
            .updates.sources] == ["github"]
    cfg = AppConfig.from_dict({"updates": {"check_every_h": "12", "mode": " OFF "}})
    assert (cfg.updates.check_every_h, cfg.updates.mode) == (12, "off"), cfg.updates
    print("values that can't be used: their defaults and a load note each, never a "
          "refusal; unknown keys noted; an unreadable source list is no source  OK")


def test_validate():
    def refused(u, words, lang="en"):
        token = i18n.set_language(lang)
        try:
            u.validate()
        except ConfigError as e:
            assert words in str(e), (words, str(e))
            return
        finally:
            i18n.reset(token)
        raise AssertionError(f"accepted: {u}")
    refused(UpdateSettings(mode="sometimes"), "The update mode must be one of")
    refused(UpdateSettings(check_every_h=0), "Check for updates every 1 to 168 hours.")
    refused(UpdateSettings(check_every_h=169), "1 to 168")
    refused(UpdateSettings(sources=[]), "Updates need a source")
    UpdateSettings(mode="off", sources=[]).validate()  # off needs none
    refused(UpdateSettings(sources=[UpdateSource("folder", path="x/y")]), "not an absolute path")
    refused(UpdateSettings(sources=[UpdateSource("folder", path=ABS + "\x00")]),
            "not a usable path")
    refused(UpdateSettings(sources=[UpdateSource("url", url="file:///etc/passwd")]),
            "is not an http:// or https:// address")
    refused(UpdateSettings(sources=[UpdateSource("url", url="https://a:b@m.example/")]),
            "user name or password")
    refused(UpdateSettings(sources=[UpdateSource("peer", node="no spaces please")]),
            "needs its ID or name")
    refused(UpdateSettings(sources=[UpdateSource("github"), UpdateSource("github")]),
            "is listed twice")
    refused(UpdateSettings(sources=[UpdateSource("url", url=f"https://m{i}.example/")
                                    for i in range(UPDATE_SOURCES_MAX + 1)]), "At most")
    refused(UpdateSettings(window=UpdateWindow([], "02:00", 60)), "one or more days")
    refused(UpdateSettings(window=UpdateWindow(["mon"], "2am", 60)), "such as 02:00")
    refused(UpdateSettings(window=UpdateWindow(["mon"], "02:00", 10)), "15 to 1440 minutes")
    refused(UpdateSettings(sources=[]), "Güncellemeler için bir kaynak", lang="tr")
    # the whole config: its part is named
    cfg = AppConfig(updates=UpdateSettings(check_every_h=0))
    assert any(p.startswith("updates:") for p in cfg.problems()), cfg.problems()
    print("validate(): modes, the interval, sources (absolute folders, http(s) URLs without "
          "credentials, node names, no duplicates, at most 8), the window; in Turkish too  OK")


def test_missed_window_and_peer_install():
    u = AppConfig.from_dict({}).updates
    assert u.window.missed == "wait" and u.allow_peer_install is False, u
    cfg = AppConfig.from_dict({"updates": {"window": {"missed": " At-Start "},
                                           "allow_peer_install": True}})
    assert cfg.updates.window.missed == "at-start" and cfg.updates.allow_peer_install is True
    assert not cfg.load_notes, cfg.load_notes
    cfg.updates.validate()
    # what can't be used: the safe value and a note, never a refusal
    for raw in ("yes", "true", 1, "on"):
        cfg = AppConfig.from_dict({"updates": {"allow_peer_install": raw}})
        assert cfg.updates.allow_peer_install is False, (raw, "on only for JSON true")
        assert any("allow_peer_install" in n for n in cfg.load_notes), (raw, cfg.load_notes)
    for raw in ("later", 3, None):
        cfg = AppConfig.from_dict({"updates": {"window": {"missed": raw}}})
        assert cfg.updates.window.missed == "wait", raw
        if raw is not None:
            assert any("window.missed" in n for n in cfg.load_notes), (raw, cfg.load_notes)
    # written and read back
    cfg = AppConfig(updates=UpdateSettings(window=UpdateWindow(["mon"], "01:00", 30, "at-start"),
                                           allow_peer_install=True))
    back = AppConfig.from_dict(json.loads(json.dumps(cfg.to_dict())))
    assert back.updates == cfg.updates and not back.load_notes, back.load_notes
    # what a save refuses
    for u, words in ((UpdateSettings(window=UpdateWindow(["mon"], "02:00", 60, "never")),
                      "After a missed maintenance window"),
                     (UpdateSettings(allow_peer_install="yes"), "updates.allow_peer_install")):
        try:
            u.validate()
        except ConfigError as e:
            assert words in str(e), (words, str(e))
        else:
            raise AssertionError(f"accepted: {u}")
    token = i18n.set_language("tr")
    try:
        UpdateSettings(window=UpdateWindow(["mon"], "02:00", 60, "never")).validate()
    except ConfigError as e:
        assert "Kaçırılan bakım penceresinden sonra" in str(e), str(e)
    else:
        raise AssertionError("accepted")
    finally:
        i18n.reset(token)
    print("window.missed (wait | at-start) and allow_peer_install (only JSON true): "
          "defaults, notes, read back, refused by validate()  OK")


def test_rings():
    # a 3.4 config.json (its updates section as 3.4 writes it): the main ring, no wait,
    # and a save writes neither key
    v34 = {"written_by": "3.4.0", "updates": {
        "mode": "auto", "sources": [{"kind": "github"}], "check_every_h": 12,
        "window": {"days": ["sat", "sun"], "start": "03:30", "length_min": 90,
                   "missed": "at-start"},
        "require_github_match": True, "allow_peer_install": True}}
    cfg = AppConfig.from_dict(json.loads(json.dumps(v34)))
    assert (cfg.updates.ring, cfg.updates.ring_wait_days) == ("main", 0), cfg.updates
    assert not cfg.load_notes, cfg.load_notes
    with tempfile.TemporaryDirectory() as tmp:
        store = ConfigStore(os.path.join(tmp, "config.json"))
        store.save(cfg)
        with open(store.path, encoding="utf-8") as fh:
            saved = json.load(fh)["updates"]
        assert saved == v34["updates"], "as 3.4 wrote it: nothing a 3.4 node would drop"
        # set: written, and read back the same
        cfg.updates.ring, cfg.updates.ring_wait_days = "early", 0
        store.save(cfg)
        with open(store.path, encoding="utf-8") as fh:
            saved = json.load(fh)["updates"]
        assert saved["ring"] == "early" and "ring_wait_days" not in saved, saved
        cfg.updates.ring, cfg.updates.ring_wait_days = "main", 3
        store.save(cfg)
        with open(store.path, encoding="utf-8") as fh:
            saved = json.load(fh)["updates"]
        assert "ring" not in saved and saved["ring_wait_days"] == 3, saved
        back = AppConfig.from_dict(json.loads(json.dumps(cfg.to_dict())))
        assert back.updates == cfg.updates and not back.load_notes, back.load_notes
    # read as written by hand
    cfg = AppConfig.from_dict({"updates": {"ring": " Early ", "ring_wait_days": "7"}})
    assert (cfg.updates.ring, cfg.updates.ring_wait_days) == ("early", 7)
    cfg.updates.validate()
    # what can't be used: the default (or the nearest days) and a note, never a refusal
    for raw, want, words in (({"ring": "beta"}, ("main", 0), "updates.ring"),
                             ({"ring": 5}, ("main", 0), "updates.ring"),
                             ({"ring_wait_days": 99}, ("main", 60), "ring_wait_days"),
                             ({"ring_wait_days": -2}, ("main", 0), "ring_wait_days"),
                             ({"ring_wait_days": 2.5}, ("main", 2), "ring_wait_days"),
                             ({"ring_wait_days": "soon"}, ("main", 0), "ring_wait_days")):
        cfg = AppConfig.from_dict({"updates": raw})
        assert (cfg.updates.ring, cfg.updates.ring_wait_days) == want, (raw, cfg.updates)
        assert any(words in n for n in cfg.load_notes), (raw, cfg.load_notes)
        cfg.updates.validate()
    # what a save refuses
    for u, words in ((UpdateSettings(ring="beta"), "The update ring must be one of early, main"),
                     (UpdateSettings(ring_wait_days=61), "The main ring waits 0 to 60 days"),
                     (UpdateSettings(ring_wait_days=-1), "The main ring waits 0 to 60 days"),
                     (UpdateSettings(ring_wait_days=True), "The main ring waits 0 to 60 days")):
        try:
            u.validate()
        except ConfigError as e:
            assert words in str(e), (words, str(e))
        else:
            raise AssertionError(f"accepted: {u}")
    token = i18n.set_language("tr")
    try:
        UpdateSettings(ring_wait_days=61).validate()
    except ConfigError as e:
        assert "Ana halka 0 ile 60 gün arası bekler." in str(e), str(e)
    else:
        raise AssertionError("accepted")
    finally:
        i18n.reset(token)
    print("ring (early | main) and ring_wait_days (0..60): a 3.4 config reads as the main "
          "ring without a wait and saves as it was; written only when not the default; "
          "notes, never a refusal; refused by validate()  OK")


def test_source_lines():
    for line, want in (("github", ("github", "")), ("  GitHub ", ("github", "")),
                       (f"folder {ABS}", ("folder", ABS)), (ABS, ("folder", ABS)),
                       ("url https://mirror.example/s2n/", ("url", "https://mirror.example/s2n/")),
                       ("http://10.0.0.5/updates", ("url", "http://10.0.0.5/updates")),
                       ("peer 0123abcd", ("peer", "0123abcd"))):
        s = update_source_from_line(line)
        assert (s.kind, s.where()) == want, (line, s)
        assert update_source_from_line(s.label()) == s, "a label reads back as itself"
    for line in ("github please", "folder", "folder relative/path", "url ftp://x/",
                 "peer", "somewhere", "../../etc"):
        try:
            update_source_from_line(line)
        except ConfigError:
            continue
        raise AssertionError(f"accepted {line!r}")
    print("Settings -> Updates source lines: github / folder / url / peer, bare addresses "
          "and absolute paths; the rest refused  OK")


def test_events():
    events = ("update_available", "update_installed", "update_failed")
    assert set(events) <= set(NOTIFY_EVENTS), NOTIFY_EVENTS
    assert not set(events) & set(NOTIFY_DEFAULT_EVENTS), "opt-in, like the others"
    assert not set(events) & set(AppConfig().notifications.events)
    from ser2netweb import notify
    assert notify.title("update_available") == "new ser2netweb release"
    token = i18n.set_language("tr")
    try:
        assert notify.title("update_installed") != "ser2netweb updated"
    finally:
        i18n.reset(token)
    print("update_available / update_installed / update_failed: notification events, off "
          "by default, with titles in both languages  OK")


def test_folder_full_paths():
    """An update folder is a full path of this system, with the same answer on every
    Python, whatever system the test runs on: on Windows a drive's or a share's path
    (released since 3.3 with os.path.isabs / ntpath.isabs, whose answer changed: Python
    3.10 refused a share's root \\\\server\\share, up to 3.12 \\x and /x were taken);
    elsewhere a path beginning with "/". The isabs functions are taken away while it runs:
    nothing may ask them."""
    import ntpath
    import posixpath

    def asked(*_a):
        raise AssertionError("isabs asked: its answer depends on the Python version")

    windows_full = ("C:\\updates", "d:/updates", "C:\\", "\\\\nas\\updates",
                    "\\\\nas\\updates\\", "\\\\nas\\share\\ser2netweb", "//nas/share",
                    "\\\\nas/share", "\\\\?\\UNC\\nas\\share", "\\\\?\\C:\\x", "\\\\.\\UNC\\nas\\s",
                    "\\\\10.0.0.5\\updates")
    windows_none = ("relative", "relative\\x", "\\updates", "/updates", "/mnt/share", "C:x",
                    "C:", "\\\\nas", "\\\\nas\\", "\\\\\\nas\\share", "\\??\\UNC\\nas\\share",
                    "\\??\\C:\\x")
    posix_full = ("/srv/updates", "/", "//nas/share", "/mnt/a b/ç")
    posix_none = ("relative", "C:\\updates", "\\\\nas\\updates", "\\updates", "~/updates")
    saved = ntpath.isabs, posixpath.isabs
    ntpath.isabs = posixpath.isabs = asked
    try:
        for path in windows_full:
            assert full_path(path, windows=True), path
            assert update_folder_problem(path, windows=True) is None, path
        for path in windows_none:
            assert not full_path(path, windows=True), path
            assert "not an absolute path" in (update_folder_problem(path, windows=True)
                                              or ""), path
        for path in posix_full:
            assert full_path(path, windows=False), path
            assert update_folder_problem(path, windows=False) is None, path
        for path in posix_none:
            assert not full_path(path, windows=False), path
            assert "not an absolute path" in (update_folder_problem(path, windows=False)
                                              or ""), path
        # the source lines of Settings -> Updates: a bare full path is a folder
        assert update_source_from_line(ABS).where() == ABS
        assert update_source_from_line(f"folder {ABS}").where() == ABS
    finally:
        ntpath.isabs, posixpath.isabs = saved
    # a folder of another system: not used here, but kept in config.json (a configuration
    # copied between computers, or read again by another release, keeps its data)
    other = "C:\\updates" if os.name != "nt" else "/srv/updates"
    assert elsewhere_folder(other) and not elsewhere_folder(ABS)
    assert elsewhere_folder("\\\\nas\\updates", windows=False)
    assert elsewhere_folder("\\updates", windows=True), "\\x: as Python before 3.13 took it"
    for path in ("relative/dir", "", "C:x", ABS + "\x00"):
        assert not elsewhere_folder(path, windows=os.name == "nt"), path
    raw = {"updates": {"sources": [{"kind": "folder", "path": other}, "github",
                                   {"kind": "folder", "path": "relative/dir"}]}}
    cfg = AppConfig.from_dict(raw)
    notes = "\n".join(cfg.load_notes)
    assert [s.kind for s in cfg.updates.sources] == ["github"], cfg.updates.sources
    assert cfg.updates.elsewhere == [{"kind": "folder", "path": other}], cfg.updates
    assert "sources[0]" in notes and "kept in config.json" in notes, notes
    assert "sources[2]" in notes and "left out" in notes, "a relative path is still dropped"
    with tempfile.TemporaryDirectory() as tmp:
        store = ConfigStore(os.path.join(tmp, "config.json"))
        store.save(cfg)
        on_disk = json.load(open(store.path, encoding="utf-8"))
        assert on_disk["updates"]["sources"] == [{"kind": "folder", "path": other},
                                                 {"kind": "github"}], "at its place"
        again = store.load()
        assert again.updates.elsewhere == [{"kind": "folder", "path": other}]
        store.save(again)   # (a second rewrite keeps it too)
        assert {"kind": "folder", "path": other} in json.load(
            open(store.path, encoding="utf-8"))["updates"]["sources"]
    # at its place among the sources, also between others and after a form's change
    mid = AppConfig.from_dict({"updates": {"sources": [
        "github", {"kind": "folder", "path": other}, {"kind": "url",
                                                      "url": "https://m.example/"}]}})
    assert mid.updates.written_sources() == [
        {"kind": "github"}, {"kind": "folder", "path": other},
        {"kind": "url", "url": "https://m.example/"}], mid.updates.written_sources()
    mid.updates.sources = mid.updates.sources[:1]   # (the URL taken off)
    assert mid.updates.written_sources() == [{"kind": "github"},
                                             {"kind": "folder", "path": other}]
    # only such a folder: the section is still written (it is no default)
    only = AppConfig.from_dict({"updates": {"sources": [{"kind": "folder", "path": other}]}})
    assert only.updates.sources == [] and only.updates.elsewhere, only.updates
    assert only.updates.to_dict()["sources"] == [{"kind": "folder", "path": other}]
    print("update folders: a drive's or a share's path on Windows (a share's root too), "
          "\\x, /x, C:x and \\??\\ none; '/...' elsewhere; the same on every Python  OK")


def main():
    test_defaults_and_old_configs()
    test_written_when_changed()
    test_notes_never_a_refusal()
    test_validate()
    test_missed_window_and_peer_install()
    test_rings()
    test_source_lines()
    test_events()
    test_folder_full_paths()
    print("\nPASS: the updates section of config.json")


if __name__ == "__main__":
    main()
