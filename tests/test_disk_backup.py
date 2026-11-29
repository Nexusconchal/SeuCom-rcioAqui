"""Cópia de segurança do banco no disco: uma por dia, guarda as últimas 7, download só para o dono da plataforma."""
import io
import sqlite3
import zipfile
from datetime import datetime, timedelta

import disk_backup
from tests.test_api import app, shop, register  # noqa: F401


def test_daily_copy_once_per_day_and_keeps_last_seven(app, shop):  # noqa: F811
    config = app.config
    start = datetime(2026, 11, 1, 12, 0, tzinfo=disk_backup.ZONE)
    first = disk_backup.make_daily(config, start)
    assert first and first.name == "seucomercio-2026-11-01.sqlite3"
    assert disk_backup.make_daily(config, start + timedelta(hours=5)) is None  # mesmo dia: não repete
    copy = sqlite3.connect(first)
    assert copy.execute("SELECT COUNT(*) FROM stores").fetchone()[0] == 1
    copy.close()
    for day in range(1, 10):
        disk_backup.make_daily(config, start + timedelta(days=day))
    names = [p.name for p in disk_backup.copies(config)]
    assert len(names) == 7 and names[0] == "seucomercio-2026-11-04.sqlite3" and names[-1] == "seucomercio-2026-11-10.sqlite3"
    assert not list(disk_backup.folder(config).glob("*.parte"))
    info = disk_backup.info(config)
    assert info["enabled"] and info["count"] == 7 and info["last"]["name"] == names[-1]


def test_download_is_only_for_the_platform_owner(app, shop):  # noqa: F811
    client, pid = shop
    other = app.test_client()
    assert register(other, "outra-loja", "other@example.com").status_code == 201
    assert client.get("/api/platform/backup").status_code == 403
    assert app.test_cli_runner().invoke(args=["grant-platform-admin", "--email", "owner@example.com"]).exit_code == 0
    assert other.get("/api/platform/backup").status_code == 403
    assert client.get("/api/platform/backup/info").json["enabled"] is True
    response = client.get("/api/platform/backup")
    assert response.status_code == 200 and response.mimetype == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert "seucomercio.sqlite3" in archive.namelist()
    history = client.get("/api/platform/summary").json["audit"]
    assert any(a["action"] == "platform.backup" for a in history)
