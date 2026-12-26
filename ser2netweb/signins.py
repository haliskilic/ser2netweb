"""When each web-UI account last signed in, and which LDAP/OIDC accounts are unused.

The times come from sign-ins.json in the data folder (3.14.0) and the audit log (its login /
oidc_login / first_run_setup records), both read once at start-up (AppState.load_sign_ins),
and from every session issued since (routes.common.Ctx.set_session). They are not in
config.json: that would save it, and push a backup out of the 50 kept, at every sign-in. The
file is there because the audit log is rotated by its size: what assistants do can fill it in
days, and an account's last sign-in must not be forgotten with it. It holds each account's name
and time, per kind of account since when sign-ins are known, and from when to when this release
recorded them ("recorded": until its last write, hourly and at the stop), nothing else; an
account that is gone leaves it. The audit log fills it on an upgrade.

A release before 3.14.0 that ran in between knows nothing of the file: its sign-ins are in the
audit log. When that begins more than a day (GAP) after the file ends, some may have been written
down nowhere: sign-ins are then known only from the log's first record on (SignIns.began), and no
account counts as unused for the time before. An empty log says nothing of the kind (a quiet
server's records grow too old, and go): the file, written until the stop, counts.

A time more than a day later than now comes from a clock that ran ahead: it counts nowhere, so
the next sign-in replaces it. (Up to a day: a clock set back a little, a record without its UTC
offset. It is over in a day.)

An LDAP/OIDC account is only a shadow of the directory's or identity provider's: it
comes back at the next sign-in while that still gives the person a role. When an admin
sets AppConfig.external_users_expire_days (0, the default, keeps every account), one not
signed in for that many days is removed by the hourly maintenance
(AppState.expire_external_accounts), so people who left don't stay in config.json and
its backups for ever. Never removed: local accounts, admins, and the last accounts
(an empty account list would open first-run setup again). An account without any
sign-in on record is only removed when the records go back that far for its kind of
sign-in — older versions did not record every LDAP sign-in; this one records every kind, from
its first start on. The assistant tokens of an account that is away rest by the same rule
(SignIns.absent, aitokens.owner_rests).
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
FILE_MAX = 4 * 1024 * 1024      # bytes written to it and read of it, at most
ACCOUNTS_MAX = 20_000           # accounts in it: the ones that signed in last
CLOCK_SET = 1_577_836_800.0     # (2020) an audit record from before: its clock was not set yet
GAP = 86400.0                   # the module docstring's day, both of them
SOURCES = ("local", "ldap", "oidc")


def read_file(path: str) -> dict[str, Any]:
    """The file as SignIns.restore() takes it ({}: there is none). Raises OSError, ValueError."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(FILE_MAX + 1)
    except FileNotFoundError:
        return {}
    if len(raw) > FILE_MAX:
        raise ValueError("it is too large")
    try:
        found = json.loads(raw)
    except RecursionError as e:
        raise ValueError("it is nested too deeply") from e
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


def _times(raw: Any, latest: float) -> dict[str, float]:
    """The times in it up to `latest` (compared as they are: 10**400 is no float)."""
    return {k: float(v) for k, v in raw.items() if not isinstance(v, bool)
            and isinstance(v, (int, float)) and 0 < v <= latest} \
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
    they sign in), and for each source since when that kind of sign-in is on record."""

    def __init__(self) -> None:
        self._last: dict[str, float] = {}       # account name -> time
        self._folded: dict[str, float] = {}     # fold(name) -> time (LDAP accounts)
        self._since: dict[str, float] = {}      # source -> its oldest sign-in on record, or
        #                                         from when this release recorded them all
        self.loaded = False                     # the file and the audit log have been read
        self.began = 0.0                        # every sign-in since then is on record
        self._until = 0.0                       # ... in the file: until then

    def note(self, name: str, source: str, when: Optional[float] = None) -> None:
        """A sign-in (a session issued) for this account, now or at `when`."""
        latest = time.time() + GAP
        when = time.time() if when is None else when
        if when > latest:
            return
        for table, key in ((self._last, name), (self._folded, fold(name))):
            if not when <= table.get(key, 0.0) <= latest:
                table[key] = when
        if when < self._since.get(source, float("inf")):
            self._since[source] = when

    def load(self, records) -> None:
        """Add the sign-ins of these audit records (AppState.read_audit: newest first), after
        the file's (restore)."""
        first, now = None, time.time()
        for record in records:
            when = _when(record.get("time", ""))
            if when is None or when > now + GAP:
                continue
            if when >= CLOCK_SET:
                first = when
            if found := sign_in_of(record):
                self.note(found[0], found[1], when)
        if not self._until:   # (there is no file yet, or it can't say)
            self.began = now if first is None else first
        elif first is not None and first <= self._until + GAP:   # (it goes on from the file)
            self.began = min(self.began, first)
        elif first is not None:
            self.began = first
        for source in SOURCES:
            self._since[source] = max(self._since.get(source, now), self.began)
        self.loaded = True

    def restore(self, kept: dict[str, Any]) -> None:
        """Add what the file has (read_file)."""
        latest = time.time() + GAP
        for name, when in _times(kept.get("accounts"), latest).items():
            for table, key in ((self._last, name), (self._folded, fold(name))):
                table[key] = max(when, table.get(key, 0.0))
        for source, when in _times(kept.get("since"), latest).items():
            self._since[source] = min(when, self._since.get(source, float("inf")))
        recorded = _times(kept.get("recorded"), latest)
        if "from" in recorded and "until" in recorded:
            self.began, self._until = recorded["from"], recorded["until"]

    def text(self, users: Iterable[User], until: float) -> str:
        """What the file holds: the sign-ins of these accounts, those there are, all of them
        up to now (`until`). At most FILE_MAX bytes: the ones that signed in last, all of them
        since the newest one left out (so that one doesn't look as if it never had)."""
        known = sorted(((when, u.username) for u in users if (when := self.last(u))), reverse=True)
        self._set_right()
        kept, room = [], FILE_MAX - 1000   # (all but the accounts: some 250 bytes)
        for when, name in known[:ACCOUNTS_MAX]:
            room -= len(json.dumps(name)) + 20   # (two spaces, ": ", the time, ",", a line's end)
            if room < 0:
                break
            kept.append((name, int(when)))
        began = max([self.began, *(when for when, _name in known[len(kept):len(kept) + 1])])
        return json.dumps({
            "accounts": dict(sorted(kept)),
            "since": {source: int(when) for source, when in sorted(self._since.items())
                      if source in SOURCES},
            "recorded": {"from": math.ceil(began), "until": int(until)}}, indent=1) + "\n"

    def _set_right(self) -> None:
        """The clock ran ahead when the records were read, and has been set right since: they
        go back to now."""
        now = time.time()
        if self.began > now + GAP:
            self.began = now
        for source, when in self._since.items():
            if when > now + GAP:
                self._since[source] = now

    def last(self, user: User) -> Optional[float]:
        """When this account last signed in (an LDAP account: in any letter case), or
        None when there is none on record."""
        when = self._folded.get(fold(user.username)) if user.source == "ldap" else \
            self._last.get(user.username)
        return when if when is not None and when <= time.time() + GAP else None

    def absent(self, user: User, since: float) -> Optional[bool]:
        """Has this account not signed in since then, as far as is on record? Not when some of
        that time isn't, for its kind of sign-in. None: the records are not read yet."""
        last = self.last(user)
        if last is not None and last >= since:
            return False
        if not self.loaded:
            return None
        self._set_right()
        # (load() gave every kind its time)
        known = self.began if last is not None else self._since.get(user.source, 0.0)
        return max(self.began, known) <= since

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
            if self.absent(u, cutoff):
                gone.append(u)
        return [] if len(gone) == len(users) else gone
