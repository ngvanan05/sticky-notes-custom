# stickynotes/backup.py
#
# Daily copy of the settings file (which holds every note) into a backups/
# folder next to it. One file per day, newest BACKUP_KEEP_DAYS kept.

import shutil
from datetime import date
from pathlib import Path

from PyQt6.QtCore import QSettings

from . import config

_PREFIX = "StickyNotesApp-"
_SUFFIX = ".conf"


def _settings_file() -> Path:
    return Path(QSettings(config.ORG_NAME, config.APP_NAME).fileName())


def backup_dir() -> Path:
    return _settings_file().parent / "backups"


def run_daily_backup() -> Path | None:
    """Copy the settings file to backups/ unless today's copy already exists.
    Returns the new backup path, or None when nothing was written."""
    settings = QSettings(config.ORG_NAME, config.APP_NAME)
    settings.sync()  # flush pending writes so the copy is current
    src = Path(settings.fileName())
    if not src.is_file():
        return None

    dest_dir = backup_dir()
    dest = dest_dir / f"{_PREFIX}{date.today().isoformat()}{_SUFFIX}"
    if dest.exists():
        return None
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    except OSError as e:
        print(f"[stickynotes] backup failed: {e}")
        return None

    # ISO dates sort chronologically as plain strings.
    old = sorted(dest_dir.glob(f"{_PREFIX}*{_SUFFIX}"))[:-config.BACKUP_KEEP_DAYS]
    for path in old:
        try:
            path.unlink()
        except OSError:
            pass
    return dest
