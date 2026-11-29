"""DATA_ON_DISK=1: o site usa o SQLite e as fotos do disco, mesmo com DATABASE_URL/STORAGE_* cadastrados."""
import pytest

from app import create_app


def test_disk_mode_ignores_supabase_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_ON_DISK", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://nao-usar.invalid/db")
    monkeypatch.setenv("STORAGE_UPLOAD_URL", "https://nao-usar.invalid/upload")
    app = create_app({"TESTING": True, "DATABASE_PATH": str(tmp_path / "loja.sqlite3"), "UPLOAD_DIR": str(tmp_path / "uploads"),
                      "RATE_LIMIT_ENABLED": False, "PUBLIC_URL": ""})
    assert app.config["DATABASE_URL"] == "" and app.config["STORAGE_UPLOAD_URL"] == ""
    assert app.test_client().get("/health").status_code == 200
    assert (tmp_path / "loja.sqlite3").exists()


def test_disk_mode_on_render_needs_the_mounted_disk(tmp_path, monkeypatch):
    for key, value in {"DATA_ON_DISK": "1", "RENDER": "true", "APP_ENV": "production", "SECRET_KEY": "x" * 40}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "loja.sqlite3"))
    with pytest.raises(RuntimeError, match="disco"):
        create_app()
