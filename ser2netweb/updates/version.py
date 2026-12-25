"""Release versions: X.Y.Z (semantic versioning), a pre-release X.Y.Z-rc.N (or any other
-suffix). What an update to a version is: a patch, a minor or a major release; a pre-release
and a version that is not newer are never offered.

Standard library only.
"""
from __future__ import annotations

import re
from typing import NamedTuple, Optional

PATCH, MINOR, MAJOR = "patch", "minor", "major"
KINDS = (PATCH, MINOR, MAJOR)

# (a number and a pre-release of a sane length only: int() refuses a text of thousands of
# digits with an error of its own, Python 3.11+)
_N = r"(?:0|[1-9][0-9]{0,8})"
_VERSION = re.compile(rf"v?(?P<major>{_N})\.(?P<minor>{_N})\.(?P<patch>{_N})"
                      r"(?:-(?P<pre>[0-9A-Za-z.-]{1,64}))?")


class Version(NamedTuple):
    major: int
    minor: int
    patch: int
    pre: str = ""   # "" for a release, else what follows the "-" (rc.1)

    @property
    def is_release(self) -> bool:
        return not self.pre

    def key(self) -> tuple:
        """What orders versions: a pre-release comes before its release, rc.2 after rc.1,
        rc.10 after rc.9."""
        pre: tuple = ()
        if self.pre:
            pre = tuple((0, int(p), "") if p.isdigit() else (1, 0, p)
                        for p in self.pre.split("."))
        return (self.major, self.minor, self.patch, 0 if self.pre else 1, pre)

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}" + (f"-{self.pre}" if self.pre else "")


def parse(text: object) -> Optional[Version]:
    """The version `text` spells (a leading "v" allowed: a tag), else None."""
    if not isinstance(text, str):
        return None
    m = _VERSION.fullmatch(text.strip())
    if m is None:
        return None
    return Version(int(m["major"]), int(m["minor"]), int(m["patch"]), m["pre"] or "")


def newer(a: object, b: object) -> bool:
    """Whether version `a` is newer than `b` (False when either can't be read)."""
    va, vb = parse(a), parse(b)
    return va is not None and vb is not None and va.key() > vb.key()


def classify(current: object, offered: object) -> Optional[str]:
    """What an update from `current` to `offered` is: PATCH (3.2.0 -> 3.2.1), MINOR
    (-> 3.3.0) or MAJOR (-> 4.0.0); None when `offered` is no update: a pre-release, not
    newer than `current`, or a version that can't be read. (From a pre-release to its own
    release, 3.3.0-rc.1 -> 3.3.0, is a patch.)"""
    cur, new = parse(current), parse(offered)
    if cur is None or new is None or not new.is_release or new.key() <= cur.key():
        return None
    if new.major != cur.major:
        return MAJOR
    if new.minor != cur.minor:
        return MINOR
    return PATCH


def pep440(version: str) -> str:
    """The version as Python packaging writes it (the wheel's and the sdist's names):
    3.3.0-rc.1 -> 3.3.0rc1, 3.3.0 as it is."""
    return re.sub(r"-rc\.(\d+)$", r"rc\1", version.strip())
