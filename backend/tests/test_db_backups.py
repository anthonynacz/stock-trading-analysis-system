"""Backups: the age shown on the dashboard, and the wiring of scripts/db-backup.sh."""
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from utils.db_backups import backup_status

REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)


def test_age(tmp_path):
    assert backup_status(NOW, "") == {"at": None, "late": None}
    assert backup_status(NOW, str(tmp_path)) == {"at": None, "late": True}
    assert backup_status(NOW, str(tmp_path / "missing"))["late"] is True
    for name, h in (("edgeflow-20261227-043000-daily.dump", 31), ("edgeflow-x.dump.tmp", 0)):
        (tmp_path / name).write_text("x")
        t = (NOW - timedelta(hours=h)).timestamp()
        os.utime(tmp_path / name, (t, t))
    assert backup_status(NOW, str(tmp_path)) == {"at": NOW - timedelta(hours=31), "late": True}
    assert backup_status(NOW - timedelta(hours=2), str(tmp_path))["late"] is False


def test_service_and_requests_are_wired():
    c = yaml.safe_load((REPO / "docker-compose.yml").read_text())
    s = c["services"]["db-backup"]
    assert s["image"] == c["services"]["db"]["image"] and "ports" not in s and "db_backups" in c["volumes"]
    assert "db_backups:/backups/db:ro" in c["services"]["backend"]["volumes"]
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    options = re.search(r"options: \[(.*)\]", yml)[1].split(", ")
    for w in ("db-backup-status", "db-backup-test"):
        assert w in options and f"| {w} |" in sh and f"|{w}|" in sh
    assert sh.index("run pre-deploy") < sh.index("docker compose up -d --build")
    for f in ("deploy.sh", "db-backup.sh"):
        subprocess.run(["bash", "-n", str(REPO / "scripts" / f)], check=True)
