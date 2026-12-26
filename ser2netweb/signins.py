"""When each web-UI account last signed in, and which LDAP/OIDC accounts are unused.

The times come from sign-ins.json in the data folder (3.14.0) and the audit log (its login /
oidc_login / first_run_setup records), both read once at start-up (AppState.load_sign_ins),
and from every session issued since (routes.common.Ctx.set_session). They are not in
config.json: that would save it, and push a backup out of the 50 kept, at every sign-in. The
file is there because the audit log is rotated by its size: what assistants do can fill it in
days, and an account's last sign-in must not be forgotten with it. It holds each account's name
and time, and per kind of account since when sign-ins are known, nothing else; an account that
is gone leaves it. The audit log fills it on an upgrade, and with what an older release that was
used in between knows.

An LDAP/OIDC account is only a shadow of the directory's or identity provider's: it
comes back at the next sign-in while that still gives the person a role. When an admin
sets AppConfig.external_users_expire_days (0, the default, keeps every account), one not
signed in for that many days is removed by the hourly maintenance
(AppState.expire_external_accounts), so people who left don't stay in config.json and
its backups for ever. Never removed: local accounts, admins, and the last accounts
(an empty account list would open first-run setup again). An account without any
sign-in in the audit log is only removed when the log goes back that far for its kind
of sign-in — older versions did not record every LDAP sign-in.
"""
from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Iterable
from typing import Any, Optional

from . import storage
from .clock import parse_stamp
from .config import User, fold


FILE = "sign-ins.json"          # in the data folder, private to ser2netweb's account
FILE_MAX = 4 * 1024 * 1024      # bytes read of it
ACCOUNTS_MAX = 20_000           # accounts in it: the ones that signed in last


def read_file(path: str) -> dict[str, Any]:
    """The file as SignIns.restore() takes it ({}: there is none). Raises OSError, ValueError."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(FILE_MAX + 1)
    except FileNotFoundError:
        return {}
    if len(raw) > FILE_MAX:
        raise ValueError("it is too large")
    found = json.loads(raw)
    if not isinstance(found, dict):
        raise ValueError("it is no JSON object")
    return found


def write_file(path: str, text: str) -> None:
    """Atomically, for this account only."""
    from .config import replace_when_free
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    replace_when_free(tmp, path)


def _times(raw: Any) -> dict[str, float]:
    return {k: float(v) for k, v in raw.items() if not isinstance(v, bool)
            and isinstance(v, (int, float)) and math.isfinite(v) and v > 0} \
        if isinstance(raw, dict) else {}


def _when(text: str) -> Optional[float]:
    """An audit record's time: local time with its UTC offset, or without one (older)."""
    return parse_stamp(text)


def sign_in_of(record: dict) -> Optional[tuple[str, str]]:
    """(account name, source) of an audit record that is a sign-in, else None:
      login            user: the name (before this version: as typed), detail "role, source";
      oidc_login       user and detail: the name (v2.7: four fields, the name in detail);
      first_run_setup  the setup page's admin, signed in at once (the command line's
                       first admin, by "(command line)", is not a sign-in)."""
    action, user, detail = record.get("action"), record.get("user", ""), record.get("detail", "")
    if action == "login" and user and "," in detail:
        return user, detail.rsplit(",", 1)[1].strip()
    if action == "oidc_login" and (user or detail):
        return user or detail, "oidc"
    if action == "first_run_setup" and user and user == detail:
        return user, "local"
    return None


class SignIns:
    """The last sign-in of each account name (LDAP names also in any letter case, as
    they sign in), and for each source the oldest sign-in on record: how far back the
    audit log knows that kind of sign-in."""

    def __init__(self) -> None:
        self._last: dict[str, float] = {}       # account name -> time
        self._folded: dict[str, float] = {}     # fold(name) -> time (LDAP accounts)
        self._since: dict[str, float] = {}      # source -> its oldest sign-in on record
        self.loaded = False                     # the file and the audit log have been read

    def note(self, name: str, source: str, when: Optional[float] = None) -> None:
        """A sign-in (a session issued) for this account, now or at `when`."""
        when = time.time() if when is None else when
        for table, key in ((self._last, name), (self._folded, fold(name))):
            if when > table.get(key, 0.0):
                table[key] = when
        if when < self._since.get(source, float("inf")):
            self._since[source] = when

    def load(self, records) -> None:
        """Add the sign-ins of these audit records (AppState.read_audit)."""
        for record in records:
            found = sign_in_of(record)
            when = _when(record.get("time", "")) if found else None
            if found and when is not None:
                self.note(found[0], found[1], when)
        self.loaded = True

    def restore(self, kept: dict[str, Any]) -> None:
        """Add what the file has (read_file)."""
        for name, when in _times(kept.get("accounts")).items():
            for table, key in ((self._last, name), (self._folded, fold(name))):
                table[key] = max(when, table.get(key, 0.0))
        for source, when in _times(kept.get("since")).items():
            self._since[source] = min(when, self._since.get(source, float("inf")))

    def text(self, users: Iterable[User]) -> str:
        """What the file holds: the sign-ins of these accounts, those there are."""
        known = [(when, u.username) for u in users if (when := self.last(u))]
        return json.dumps({
            "accounts": {name: int(when) for when, name in
                         sorted(sorted(known, reverse=True)[:ACCOUNTS_MAX], key=lambda e: e[1])},
            "since": {source: int(when) for source, when in sorted(self._since.items())
                      if source in ("local", "ldap", "oidc") and math.isfinite(when)}},
            indent=1) + "\n"

    def last(self, user: User) -> Optional[float]:
        """When this account last signed in (an LDAP account: in any letter case), or
        None when there is none on record."""
        if user.source == "ldap":
            return self._folded.get(fold(user.username))
        return self._last.get(user.username)

    def expired(self, users: list[User], days: int, now: Optional[float] = None) -> list[User]:
        """The LDAP/OIDC accounts not signed in for `days` (see the module docstring), now by
        storage.now(): a system clock stepped ahead meanwhile removes none early."""
        if days <= 0 or not self.loaded:
            return []
        cutoff = (storage.now() if now is None else now) - days * 86400
        gone = []
        for u in users:
            if u.source not in ("ldap", "oidc") or u.role == "admin":
                continue
            last = self.last(u)
            if last is not None and last < cutoff:
                gone.append(u)
            elif last is None and self._since.get(u.source, float("inf")) <= cutoff:
                gone.append(u)
        return [] if len(gone) == len(users) else gone
