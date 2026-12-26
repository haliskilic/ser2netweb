"""A one-file build of ser2netweb (PyInstaller) whose program file is replaced while it
runs: windows.py's exe and linux.py's binary run by hand.

Such a process reads each of its own modules from its program file, by path, when it is
imported for the first time. Once another release's file is at that path, those reads would
use the old file's table on the new file's bytes; so the process is pointed at the name the
old file has from then on (point_at()).

Standard library only.
"""
from __future__ import annotations

import os
from typing import Any, Optional

# what PyInstaller's launcher tells the process it starts: the program file it is of
LAUNCHER_ARCHIVE = "_PYI_ARCHIVE_FILE"


def same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def running_archive(exe: str) -> Any:
    """PyInstaller's reader of the modules inside the running one-file exe, when it reads
    them from `exe` by that path: it opens the file again for each module that is loaded
    later, so a process whose exe was renamed and replaced would read the new file with the
    old one's table. None for anything else (not such a build, a PyInstaller that works
    another way): then the exe is not replaced while it runs."""
    try:
        import pyimod02_importers
    except ImportError:
        return None
    reader = getattr(pyimod02_importers, "pyz_archive", None)
    path = getattr(reader, "_filename", None)
    if not isinstance(path, str) or not callable(getattr(reader, "extract", None)) \
            or not same_file(path, exe):
        return None
    return reader


def point_at(reader: Any, path: str, launcher: Optional[str]) -> None:
    """The running process reads its modules from `path`, its exe under a new name. With
    `launcher` (what PyInstaller's launcher is to find in the environment as this process's
    exe) a ser2netweb exe this process starts by the old path, as the CAN database parser,
    is not taken for a part of this process: the launcher compares the two, and one that is
    another version must unpack its own files."""
    reader._filename = path
    if launcher is not None:
        os.environ[LAUNCHER_ARCHIVE] = launcher
