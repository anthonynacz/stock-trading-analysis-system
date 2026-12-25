"""Age of the newest database backup, for /status. The files are written by scripts/db-backup.sh; read-only here."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

LATE_AFTER = timedelta(hours=30)          # one a day at 04:30 ET, plus slack


def newest_backup(directory: str | None = None) -> datetime | None:
    d = directory if directory is not None else os.environ.get("DB_BACKUP_DIR", "")
    try:
        times = [p.stat().st_mtime for p in Path(d).glob("edgeflow-*.dump")] if d else []
    except OSError:
        return None
    return datetime.fromtimestamp(max(times), timezone.utc) if times else None


def backup_status(now: datetime | None = None, directory: str | None = None) -> dict:
    """{"at", "late"}; late is None where no backup folder is configured (local development)."""
    d = directory if directory is not None else os.environ.get("DB_BACKUP_DIR", "")
    if not d:
        return {"at": None, "late": None}
    at = newest_backup(d)
    return {"at": at, "late": at is None or (now or datetime.now(timezone.utc)) - at > LATE_AFTER}
