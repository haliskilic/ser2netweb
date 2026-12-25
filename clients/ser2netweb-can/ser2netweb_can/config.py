"""Where the server's URL and the token come from: the arguments, else the environment
(SER2NETWEB_URL, SER2NETWEB_TOKEN, SER2NETWEB_CA_FILE, SER2NETWEB_FINGERPRINT), else a
small INI file (Python 3.9 has no TOML reader):

    ~/.config/ser2netweb-can.ini        ($XDG_CONFIG_HOME when set)
    %APPDATA%\\ser2netweb-can.ini        (Windows)

    [default]
    url = https://lab-pc:8080
    token = s2n_...
    # fingerprint = sha256:AB:CD:...   (a self-signed certificate)
    # ca_file = C:\\certs\\lab-ca.pem
    # bus = lab-can                    (the bus when none is named)

    [rig2]
    url = https://rig2:8080
    token = ...

A section other than [default] is chosen with --profile (python-can: profile=...); its
values then come before the environment's."""
from __future__ import annotations

import configparser
import logging
import os
import stat
import sys
from dataclasses import dataclass
from typing import List, Mapping, Optional, Tuple

from .tls import TlsOptions

log = logging.getLogger("ser2netweb_can")
FILE_NAME = "ser2netweb-can.ini"
DEFAULT_PROFILE = "default"
ENV = {"url": "SER2NETWEB_URL", "token": "SER2NETWEB_TOKEN", "ca_file": "SER2NETWEB_CA_FILE",
       "fingerprint": "SER2NETWEB_FINGERPRINT"}
KEYS = ("url", "token", "ca_file", "fingerprint", "bus")


@dataclass
class ClientSettings:
    url: str = ""
    token: Optional[str] = None
    ca_file: Optional[str] = None
    fingerprint: Optional[str] = None
    bus: Optional[str] = None      # the bus to use when none is named
    source: str = ""               # where the URL came from (for messages)

    def tls(self) -> TlsOptions:
        return TlsOptions(ca_file=self.ca_file, fingerprint=self.fingerprint)


def config_file(env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None) -> str:
    env = os.environ if env is None else env
    platform = platform or sys.platform
    if platform == "win32":
        base = env.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    else:
        base = env.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, FILE_NAME)


def read_file(path: str, profile: str = DEFAULT_PROFILE) -> dict[str, str]:
    """The keys of one section of the INI file ({} when there is no such file); ValueError
    for a file that is not INI or names a profile it does not have."""
    if not os.path.exists(path):
        if profile != DEFAULT_PROFILE:
            raise ValueError(f"no profile [{profile}]: {path} does not exist")
        return {}
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with open(path, encoding="utf-8-sig") as fh:   # (Windows editors write a BOM)
            parser.read_file(fh)
    except (OSError, UnicodeDecodeError, configparser.Error) as e:
        raise ValueError(f"{path}: {e}") from None
    if not parser.has_section(profile):
        if profile != DEFAULT_PROFILE:
            raise ValueError(f"{path} has no profile [{profile}]")
        return {}
    values = {k: v.strip() for k, v in parser.items(profile) if k in KEYS and v.strip()}
    unknown = sorted(k for k, _v in parser.items(profile) if k not in KEYS)
    if unknown:
        log.warning("%s [%s]: unknown keys %s (known: %s)", path, profile, ", ".join(unknown),
                    ", ".join(KEYS))
    if values.get("token") and os.name == "posix":
        try:
            mode = os.stat(path).st_mode
            if mode & (stat.S_IRGRP | stat.S_IROTH):
                log.warning("%s holds a token and other users may read it: chmod 600 %s",
                            path, path)
        except OSError:
            pass
    return values


def load_settings(*, url: Optional[str] = None, token: Optional[str] = None,
                  ca_file: Optional[str] = None, fingerprint: Optional[str] = None,
                  profile: Optional[str] = None, path: Optional[str] = None,
                  env: Optional[Mapping[str, str]] = None) -> ClientSettings:
    """The settings, each from the first place that has it: the arguments, the environment,
    the config file's [default]; a profile named here comes before the environment."""
    env = os.environ if env is None else env
    # (stripped as the file's values are: a line end after a token is not part of it)
    given = {key: value.strip() if value else value for key, value in (
        ("url", url), ("token", token), ("ca_file", ca_file), ("fingerprint", fingerprint))}
    path = path or config_file(env)
    from_file = read_file(path, profile or DEFAULT_PROFILE)
    from_env = {key: env.get(name, "").strip() for key, name in ENV.items()}
    places: List[Tuple[str, Mapping[str, Optional[str]]]] = [
        ("the arguments", given), (path, from_file), ("the environment", from_env)]
    if not profile:
        places[1], places[2] = places[2], places[1]
    out = ClientSettings()
    for key in KEYS:
        for where, values in places:
            if values.get(key):
                setattr(out, key, values[key])
                if key == "url":
                    out.source = ENV["url"] if where == "the environment" else where
                break
    out.url = out.url or ""
    return out
