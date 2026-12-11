"""Prepare macOS Qt plugins before QApplication scans their directory."""

from __future__ import annotations

import os
import stat
import sys
from itertools import chain
from pathlib import Path


def _clear_hidden_flags(directory: Path) -> int:
    changed = 0
    for path in chain((directory,), directory.rglob("*")):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            continue
        if info.st_flags & stat.UF_HIDDEN:
            os.chflags(path, info.st_flags & ~stat.UF_HIDDEN, follow_symlinks=False)
            changed += 1
    return changed


def prepare_qt_plugins() -> int:
    """Clear only UF_HIDDEN in the selected PySide6 installation's plugin tree.

    Qt skips hidden plugin files even when their directory is configured and
    loading the same dylib explicitly succeeds. Repair this at every startup,
    since installing packages can restore the attribute. Other flags, file
    contents and symbolic-link targets remain untouched.
    """
    if sys.platform != "darwin":
        return 0

    from PySide6.QtCore import QLibraryInfo

    directory = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath))
    if not directory.is_dir():
        raise RuntimeError(f"Не найдена папка плагинов Qt: {directory}")
    return _clear_hidden_flags(directory)
